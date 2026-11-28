# -*- coding: utf-8 -*-
"""文件导入任务服务（2026-09-30 导入功能，方案文档 §3.2）。

职责：import_tasks 任务表读写 + PDF 转换 worker（PaddleOCR-VL Job 驱动）。

Worker 线程显式约束（评审 MF-3）：
- 不触碰 Flask g / 请求上下文，user_id 等全部显式传参；
- DB 连接一律 get_kms().db_manager.get_connection() + try/finally 归还池；
- 全局信号量限并发 2（Paddle 队列满 400/10010 时排队而非打爆）；
- 进程重启时 pending/running 遗留任务由 recover_tasks_on_startup 置 failed。

产物规则（用户确认）：
- MD 转出 <名>.md 到目标目录；原 PDF 与切图均存 <目标>/附件/；
- 写盘后一律 upsert_note_content 同步入库（MF-5，笔记面板可见）；
- 图片重命名 img_<task>_<页>_<序><ext>，MD 引用同步替换（含 URL 编码变体）。
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests

from logger_module import debug_logger as log
from services import paddle_doc_client as paddle

ATTACH_DIR_NAME = "附件"
POLL_INTERVAL_S = 5
POLL_TIMEOUT_S = 20 * 60          # 讲义场景一般 <3min，留足余量
POLL_TRANSIENT_MAX_FAILS = 12     # 连续网络抖动容忍上限（×5s=1分钟），超过才判死
MAX_FILES_PER_JOB = 200           # 页数无硬限，超 200 页提示耗时较长（由前端展示）
PDF_TEXT_MIN_CHARS = 300          # 文本层判定下限：低于此视为扫描件回落 OCR
PDF_PAGE_TEXT_MIN = 30            # 逐页有效文字下限：不足视为图像页（扫描/水印/页脚噪声），需补 OCR
PDF_IMG_MIN_SIDE = 120            # 文本层插图过滤：短边小于此尺寸视为图标/头像噪声
PDF_IMG_QR_MIN = 250              # 近似正方形且边长≥此值视为二维码/公众号名片图（打印页广告位）
PDF_IMG_NOISE_FILTER = False      # 噪声过滤总开关（用户 2026-10-01 确认：保留所有内嵌图，默认关）
_SEM = threading.Semaphore(2)     # 转换并发预算（评审优化项 5）

_ALLOWED_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}

_SURROGATE_RE = re.compile("[\ud800-\udfff]")   # 孤立/成对代理位探测（C 层扫描，供 _clean_surrogates 快速路径）
# 代理对被 TJ kerning 空格拆开的重组（《测试.pdf》探针实锤 0xd835 0x20 0xdc43）；
# 不跨 \n：跨换行相邻多为结构性丢低位（d835 0xa d835）且合并会破坏行对齐。
_SURR_GAP_RE = re.compile("([\ud800-\udbff])[ \t\u00a0]{1,3}([\udc00-\udfff])")


def _now() -> str:
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


# ---------------------------------------------------------------- 任务表 CRUD

def create_task(user_id: str, file_name: str, folder_path: str, kind: str,
                result_md: str = "", result_pdf: str = "", status: str = "pending",
                parent_task_id: str = "", seg_from: int | None = None, seg_to: int | None = None,
                progress_json: str = "") -> str:
    """创建任务，返回对外业务键 task_id（非自增 id，适配层兼容见 schema_import 注释）。

    2026-10-04 大PDF分段：新增 status/parent_task_id/seg_from/seg_to/progress_json，支持主任务与段子任务登记。
    """
    tid = uuid.uuid4().hex[:16]
    now = _now()
    # 必须 with 上下文（__exit__ commit）；close() 对 PG 是 rollback 归还，写入会丢失
    with _db() as conn:
        conn.execute(
            "INSERT INTO import_tasks (task_id, user_id, file_name, folder_path, kind, status,"
            " progress_json, result_md, result_pdf, remote_job_id, error, parent_task_id, seg_from, seg_to, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, user_id, file_name, folder_path, kind, status, progress_json, result_md, result_pdf, "", "",
             parent_task_id, seg_from, seg_to, now, now),
        )
    return tid


def update_task(task_id: str, **fields) -> None:
    """字段名限定为表列（代码内常量使用，不接受外部输入作列名）。"""
    allowed = {"status", "progress_json", "result_md", "result_pdf", "remote_job_id", "error",
               "updated_at", "parent_task_id", "seg_from", "seg_to"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _db() as conn:
        conn.execute(f"UPDATE import_tasks SET {cols} WHERE task_id = ?", (*fields.values(), task_id))


def get_task(task_id: str, user_id: str) -> dict | None:
    """按 (id, user_id) 查询——强制用户隔离，防横向越权（评审优化项 2）。

    列索引访问，避免 sqlite/psycopg2 两种 row 形态差异。
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT status, progress_json, result_md, error, file_name FROM import_tasks WHERE task_id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return {
        "status": row[0],
        "progress_json": row[1] or "",
        "result_md": row[2] or "",
        "error": row[3] or "",
        "file_name": row[4] or "",
    }


def get_book_task(task_id: str, user_id: str) -> dict | None:
    """书籍主任务完整行（供 book/convert 接口定位原件与段信息）。强制用户隔离。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT kind, status, progress_json, result_pdf, folder_path, file_name, error"
            " FROM import_tasks WHERE task_id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return {"kind": row[0], "status": row[1], "progress_json": row[2] or "",
            "result_pdf": row[3] or "", "folder_path": row[4] or "", "file_name": row[5] or "", "error": row[6] or ""}


def find_book_task_by_pdf(user_id: str, result_pdf: str) -> dict | None:
    """按原件绝对路径反查书籍主任务行（前端从笔记树 pdf 路径打开 viewer/转换面板时定位 main_task_id）。

    强制 (user_id, kind='pdf_book', result_pdf) 三条件，避免跨用户/跨类型命中。
    同路径多行（删书后原路径重新导入，旧行未清干净时）：取最新创建且**原件实际存在**的行，
    全部缺失则返回 None（防僵尸行遮蔽新书，2026-10-07）。
    """
    with _db() as conn:
        rows = conn.execute(
            "SELECT task_id, status, progress_json, folder_path, file_name, error"
            " FROM import_tasks WHERE user_id = ? AND kind = 'pdf_book' AND result_pdf = ?"
            " ORDER BY created_at DESC, id DESC",  # created_at 秒级精度，同秒并列时用 BIGSERIAL 主键兜底
            (user_id, result_pdf),
        ).fetchall()
    if not rows or not os.path.isfile(result_pdf):  # 无行或原件已不在磁盘：整书已删，视为未命中
        return None
    row = rows[0]  # 已按新→旧排序，取最新行
    return {"kind": "pdf_book", "task_id": row[0], "status": row[1], "progress_json": row[2] or "",
            "result_pdf": result_pdf, "folder_path": row[3] or "", "file_name": row[4] or "", "error": row[5] or ""}


def purge_book_tasks_under(user_id: str, target: Path) -> list[str]:
    """书籍任务同存同删（2026-10-07）：书文件夹/原件被删后回收其 pdf_book 主任务行及子任务行。

    否则僵尸主任务行会被路径反查命中，转换面板报“原件丢失”并遮蔽后续同名重导入的新书。
    匹配：result_pdf 位于 target 路径下（含相等）的 pdf_book 行，连带删除 parent_task_id
    指向它们的子任务行（不限子行 kind，历史 pdf_segment 形态一并回收）。
    大小写：normcase + lower，Windows/POSIX 语义一致。返回被删主任务 task_id 列表。
    已知限制：删文件与扫库之间存在极小并发窗口（删目录瞬间并行重导入同名书可能误删新行），
    单机桌面顺序操作下可忽略；即便发生，重新导入即可恢复，不产生数据损坏。
    """
    t = os.path.normcase(str(Path(target).resolve(strict=False))).lower()
    purged: list[str] = []
    with _db() as conn:
        rows = conn.execute(
            "SELECT task_id, result_pdf FROM import_tasks"
            " WHERE user_id = ? AND kind = 'pdf_book'",
            (user_id,),
        ).fetchall()
        ids = [r[0] for r in rows
               if r[1] and (lambda p: p == t or p.startswith(t + os.sep))(
                   os.path.normcase(str(Path(r[1]).resolve(strict=False))).lower())]
        for tid in ids:
            conn.execute("DELETE FROM import_tasks WHERE parent_task_id = ?", (tid,))
            conn.execute("DELETE FROM import_tasks WHERE task_id = ?", (tid,))
        purged = ids
    if purged:
        log.log("import", "book_tasks_purged", "success",
                {"target": str(target), "mains": purged})
    return purged


def active_segment_states(main_task_id: str, user_id: str) -> dict[tuple[int, int], tuple[str, str]]:
    """查该书籍下未清理的 convert_segment 任务行，返回 {(seg_from,seg_to): (state, error)}。

    仅供面板展示“转换中/失败”态与失败原因（评审 m3）；已转判定仍以文件系统为权威（审核 P1-5）。
    同段多行时：failed 优先于 running（便于展示可重试的失败原因）。
    """
    out: dict[tuple[int, int], tuple[str, str]] = {}
    with _db() as conn:
        rows = conn.execute(
            "SELECT seg_from, seg_to, status, error FROM import_tasks"
            " WHERE parent_task_id = ? AND user_id = ? AND kind = 'convert_segment'",
            (main_task_id, user_id),
        ).fetchall()
    for r in rows:
        if r[0] is None or r[1] is None:
            continue
        key = (int(r[0]), int(r[1]))
        st = r[2]
        err = r[3] or ""
        if st == "failed":
            out[key] = ("failed", err)
        elif st in ("pending", "running") and key not in out:
            out[key] = ("running", err)
    return out


def recover_tasks_on_startup(conn_factory) -> None:
    """启动恢复：中断任务置 failed；顺带懒清理 30 天前记录。"""
    try:
        with conn_factory() as conn:
            conn.execute(
                "UPDATE import_tasks SET status = 'failed', error = '服务重启中断，请重新导入', updated_at = ?"
                " WHERE status IN ('pending', 'running')", (_now(),))
            cutoff = (dt.datetime.utcnow() - dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            # 2026-10-04 大PDF分段：书籍主任务永不删（产物文件在，但主任务聚合依赖此行）；
            # 有 error 的失败行也不删（保留标红供用户重转）；仅清理正常完成/取消的早期普通导入。
            conn.execute(
                "DELETE FROM import_tasks WHERE created_at < ?"
                " AND NOT (kind = 'pdf_book' OR error <> '')", (cutoff,))
    except Exception as e:  # noqa: BLE001 建表失败不阻断启动（与 schema 初始化同层级容错）
        log.log_error("import", "startup_recover_failed", e)


# ---------------------------------------------------------------- 工具

def uniquify_name(directory: Path, name: str) -> str:
    """重名自动加 _1/_2 后缀（对齐页面既有"新建笔记N"风格）。"""
    p = Path(name)
    stem, ext = p.stem, p.suffix
    candidate, i = name, 1
    while (directory / candidate).exists():
        candidate = f"{stem}_{i}{ext}"
        i += 1
    return candidate


def decode_text_bytes(data: bytes) -> str:
    """TXT/MD 解码：BOM 识别 utf-8/utf-16 → utf-8 → gb18030 回退（Windows 记事本常见）。"""
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gb18030", errors="replace")


# ---------------------------------------------------------------- 文本层后处理（2026-10-01 二轮修复）
#
# pypdf 直读的文本层有三类版面噪声，必须清洗后才能作为笔记正文：
# 1) 康熙部首变体字（⼈⾼⽉⻚…，网页字体 ToUnicode 映射到部首码点）→ NFKC 归一；
# 2) 硬换行断句（打印版式按栏宽折行，句子被腰斩）→ 软换行合并重排；
# 3) 网页打印装饰（公众号侧栏/推荐位/广告）→ 已知特征行整行剔除。

_END_PUNCT = "。！？；!?;:"          # 段落收束标点
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
# 康熙部首 U+2F00-2FDF / CJK 部首补充 U+2E80-2EFF / 兼容表意文字 U+F900-FAFF
_RADICAL_RANGES = ((0x2E80, 0x2FDF), (0xF900, 0xFAFF))
# 公众号打印页典型装饰行（行首匹配即整行丢弃；只收高置信特征，防误杀正文）
_CHROME_RE = re.compile(
    r"^(喜欢此内容的人还喜欢|收录于合集|#[^#\s]+\d+#|【腾讯云】|腾讯云福利|关注公众号|支持小薇|"
    r"觉得不错[，,]请点个|版权声明[：:]|学习交流之用|送免费机器|买云服务器|发表于|Java知音|"
    r"DotNet开发跳槽|\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})"
)
# 尾部推荐位区特征：命中后丢弃本页剩余行（打印页侧栏标题串流尾，空行/分页重置）
_TAIL_RE = re.compile(r"^(上[一二]篇[·・]|下[一二]篇[·・]|推荐\d+[个大])")
# 字体解码失败垃圾 token（2026-11-04 九下数学页脚乱码）：无 ToUnicode 的装饰字体
# 解出必含 C0/C1 控制字符的拉丁碎片串（如出版社名 SNN\x1c^\x08…），正常正文零控制字符
_CTRL_CH_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# CJK 部首补充区（U+2ED0-2EF3）NFKC 无映射，手工还原简体正字
_RADICAL_SRS = {"⻓": "长", "⻢": "马", "⻔": "门", "⻚": "页", "⻜": "飞", "⻝": "食",
                "⻉": "贝", "⻩": "黄", "⻰": "龙", "⻛": "风", "⻣": "骨", "⻦": "鸟",
                "⻥": "鱼", "⻄": "西", "⻅": "见", "⻋": "车", "⻝": "食", "⻑": "长"}


def _normalize_layer_chars(text: str) -> str:
    out = []
    for ch in text:
        cp = ord(ch)
        if any(a <= cp <= b for a, b in _RADICAL_RANGES):
            n = unicodedata.normalize("NFKC", ch)
            out.append(_RADICAL_SRS.get(n, n) if n != ch else _RADICAL_SRS.get(ch, ch))
        else:
            out.append(ch)
    return "".join(out)


def _join_wrapped(prev: str, nxt: str) -> str:
    """软换行拼接：ASCII 词边界补空格（英文单词跨行），中文直接连写；URL 跨行不加空格。"""
    a, b = prev[-1], nxt[0]
    if "http" in prev:
        return prev + nxt
    if a.isascii() and a.isalnum() and b.isascii() and b.isalnum():
        return prev + " " + nxt
    return prev + nxt


def postprocess_pdf_text_layer(text: str, images: dict[int, str] | None = None) -> str:
    """文本层清洗：部首归一 + 断行重排成段落 + 装饰行剔除。纯函数，便于单测。

    images：标记序号→附件内相对文件名；正文中 \x00IMG{n} 标记行在重排时断段并替换为图片引用。
    书籍段额外支持行级标记（PDF④ tidy_book_text 产出，旧路径不会出现故零影响）：
    \x01{n} 标题行→独立成段加 # 前缀；\x02 硬独立行（目录项）→去标记后独立成段。
    """
    text = _normalize_layer_chars(text)
    paragraphs: list[str] = []
    cur = ""
    tail = False

    def flush():
        nonlocal cur
        if cur:
            paragraphs.append(cur)
            cur = ""

    for raw in text.split("\n"):
        s = raw.strip()
        if s.startswith("\x00IMG"):
            flush()
            if images:
                n = int(s[4:] or 0)
                name = images.get(n)
                if name:
                    paragraphs.append(f"![图片]({ATTACH_DIR_NAME}/{name})")
            continue
        if s.startswith("\x01"):        # 标题标记（tidy_book_text）
            flush()
            try:
                lvl = max(1, min(4, int(s[1:2])))
            except ValueError:
                lvl = 2
            title = s[2:].strip()
            if title:
                paragraphs.append("#" * lvl + " " + title)
            continue
        if s.startswith("\x02"):         # 硬独立行（目录项等）
            flush()
            if s[1:].strip():
                paragraphs.append(s[1:].strip())
            continue
        if _CTRL_CH_RE.search(s):        # 含控制字符的空格分隔 token 整剔（字体解码垃圾；行级标记已在上方处理）
            s = " ".join(t for t in s.split(" ") if t and not _CTRL_CH_RE.search(t)).strip()
            if not s:
                flush()
                tail = False
                continue
        if not s:
            flush()
            tail = False       # 分页/空行重置推荐位区状态，防误杀后续页正文
            continue
        if tail or _TAIL_RE.match(s):
            flush()
            tail = True        # 进入尾部推荐位：本页剩余全弃
            continue
        if _CHROME_RE.match(s) or "cps_key" in s or "tencent.com/act" in s or "本公众号立即删除" in s:
            flush()
            continue
        if cur and not _CJK_RE.search(cur) and _CJK_RE.search(s):
            flush()          # 纯英文短标题行（如 "Read uncommitted"）独立成段
        if len(s) <= 2:
            flush()          # 折行尾悬字（"目""呀"）/代码行号：独立成段，不上下文粘连
            paragraphs.append(s)
            continue
        if not cur:
            cur = s
        else:
            cur = _join_wrapped(cur, s)
        if cur[-1] in _END_PUNCT:
            flush()
    flush()
    # 碎片过滤：悬空 1-2 字（数字行号保留）；纯 ASCII 的 hex 长串/hash 残片、短 URL 参数串
    def _junk(p: str) -> bool:
        if len(p) <= 2 and not p.isdigit():
            return True
        if p.isascii() and re.search(r"[0-9a-fA-F]{16,}", p):
            return True
        if p.isascii() and " " not in p and len(p) <= 12 and any(c in p for c in "?=&%+"):
            return True
        return bool(re.fullmatch(r"[^\s]*[=&][^\s]*", p)) and not _CJK_RE.search(p) and " " not in p
    kept = [p for p in paragraphs if not _junk(p)]
    return "\n\n".join(kept)


# ---------------------------------------------------------------- 书籍段规则后处理（PDF④ 2026-10-07）

_BOOK_WATERMARK_RE = re.compile(r"图灵社区会员\s*\S*\s*专享.{0,12}尊重版权")
# 目录点线行：标题 + ≥4 个引导点/省略号 + 尾页码（实测本书目录行尾常带一个空格）
_BOOK_TOC_RE = re.compile(r"^(?P<title>.{2,70}?)\s*[.\u2026\u00b7]{4,}\s*(?P<pg>\d{1,4})\s*$")
_HEI_FONT_TOKENS = ("simhei", "htjw", "hei", "bold")   # 黑体/粗体字体名特征（标题体）
# 图表题注行：行首「图/表x-x + 空格 + 文字」（正文引用如“图1-1集中展示了”数字后无空格，不会误命中）
_BOOK_CAP_RE = re.compile(r"^(?P<no>[图表]\s*\d{1,2}\s*[-\u2013\u2014]\s*\d{1,3})\s+(?P<rest>\S.{1,80})$")


def _align_font_lines(lines: list[str], font_lines: list[list]) -> list[list | None] | None:
    """贪心双指针把行级字体元数据对齐到 txt 行（容忍局部行数失配：y 微跳多切/漏切行）。

    匹配率（非空 txt 行中获得元数据的比例）< 0.7 返回 None → 调用方跳过元数据级规则。
    """
    def _roweq(ft: str, t: str) -> bool:
        if ft == t:
            return True
        # 前缀匹配：目录页点线常成为独立 fl 行（fl 行是 txt 行的前缀），允许对齐取元数据
        if not ft or not t:
            return False
        short, lng = (ft, t) if len(ft) <= len(t) else (t, ft)
        return len(short) >= 4 and lng.startswith(short)

    fmap: list[list | None] = [None] * len(lines)
    j = 0
    matched = nonempty = 0
    for i, ln in enumerate(lines):
        t = ln.strip()
        if t:
            nonempty += 1
        # 跳过元数据侧的空行/不匹配冗余行（最多前瞻 3 行，防错位雪崩）
        j2 = j
        while j2 < len(font_lines) and j2 < j + 3 and not _roweq(font_lines[j2][0].strip(), t):
            j2 += 1
        if j2 < len(font_lines) and _roweq(font_lines[j2][0].strip(), t):
            fmap[i] = font_lines[j2]
            if t:
                matched += 1
            j = j2 + 1
    if nonempty and matched / nonempty < 0.7:
        return None
    return fmap


def tidy_book_text(txt: str, font_lines: list[list] | None, page_h: float) -> str:
    """书籍段页级规则后处理（方案 A，用户 2026-10-07 裁定）：用行级字体元数据修复四类形态。

    R1 标题：行代表字号≥1.15×正文基准，且行内含黑体/粗体族片段（主导字体，或 hei_fs 兜底：
       黑体片段字号≥1.15×基准且黑体覆盖行内≥半数汉字，防正文内联黑体强调误判；
       按汉字覆盖率而非全字符计，「1.6 Python语言的优势」类拉丁占比高的真实标题不被误杀）
       → \x01{lvl} 标记（≥1.8× 为 H1，≥1.3× 为 H2，其间为 H3），断开与正文粘连并补层级；
       正文基准=含 CJK 且≥ 30 字长行的字号众数（防代码/图表页 9~12pt 碎片带偏），无长行回退全体众数；
       页眉/页脚：行 y 位于顶/底边距带（0.885h~h 或 0.01h~0.045h，外层已限 0≤y≤h）且为短行（≤34 字）才整行剔除
       ——文字矩阵变换残留的异常坐标（y=0/负值/超大）不得误伤正文长行；
    R2 装饰：连续 ≥3 行纯数字（导航图编号/代码行号串流）整组剔除；水印行剔除；
    R3 目录：点线行改写为 \x02- 标题 · 页码（硬独立成段，不再粘成巨型单段）；
    R4 题注：「图/表x-x + 空格 + 文字」行 → 编号加粗并硬独立成段（纯文本规则，不依赖元数据）。

    双层降级：R1（标题/页眉，需字体元数据）仅在 font_lines 与 txt 行数对齐时应用；
    R2/R3/R4 与水印、域错误剔除为纯文本规则，任何页都可应用。保守优先：宁可不美化，不可错删正文。
    不改动任何正文文字内容（逐字保留，只加标记/剔噪声）。
    """
    lines = txt.split("\n")
    out: list[str] = list(lines)

    def blank(i: int) -> None:
        out[i] = ""

    # R1（元数据级）：页眉页脚剔除 + 标题标记——行对齐成功且页高已知才启用
    fmap = _align_font_lines(lines, font_lines) if (font_lines and page_h > 0) else None
    if fmap is not None:
        def _mode_fs(pred) -> float:
            c = Counter(round(f[1], 1) for f in font_lines if pred(f) and 4.0 <= f[1] <= 40.0)
            return c.most_common(1)[0][0] if c else 0.0
        # 正文基准优先取「含 CJK 且 ≥30 字长行」的字号众数（代码/图表页短碎片不污染），无则回退全体
        body_fs = _mode_fs(lambda f: len(f[0].strip()) >= 30 and _CJK_RE.search(f[0])) \
            or _mode_fs(lambda f: bool(f[0].strip()))
        if body_fs:
            for i, meta in enumerate(fmap):
                if meta is None:
                    continue
                _text, fs, dom, _x, y = meta[:5]
                d = dom.lower()
                # 旧元数据行（无第 6 字段）降级用主导字体判定
                hei = meta[5] if len(meta) > 5 else (fs if any(tok in d for tok in _HEI_FONT_TOKENS) else 0.0)
                # 第 7 字段=黑体片段对行内汉字的覆盖率（旧元数据无此字段视为 1.0，行为不变）
                hratio = meta[6] if len(meta) > 6 else 1.0
                s = out[i].strip()
                if not s or s.startswith(("\x00", "\x01", "\x02")):
                    continue
                if y is not None and len(s) <= 34 and 0 <= y <= page_h \
                        and (0.885 * page_h <= y or 0.01 * page_h <= y <= 0.045 * page_h):
                    blank(i)  # 页眉/页脚边距带（实测本书页眉 y=615.7/h=683=0.90）仅短行
                    continue
                if (len(s) <= 30 and not s.isdigit() and _CJK_RE.search(s)
                        and fs >= body_fs * 1.15
                        and (any(tok in d for tok in _HEI_FONT_TOKENS)
                             or (hei >= body_fs * 1.15 and hratio >= 0.5))):
                    lvl = "1" if fs >= body_fs * 1.8 else ("2" if fs >= body_fs * 1.3 else "3")
                    out[i] = f"\x01{lvl} " + s

    # 文本级剔除：水印行 + Word 域错误残留行（不依赖元数据，失配页同样生效）
    for i, s in enumerate(out):
        st = s.strip()
        if st and (_BOOK_WATERMARK_RE.search(st) or "错误！文档中没有指定样式的文字" in st):
            blank(i)
    # R2：连续纯数字装饰行整组剔除（≥3 行才处理，孤行数字保留交给既有清洗）
    i = 0
    while i < len(out):
        if re.fullmatch(r"\d{1,4}", out[i].strip()):
            j = i
            while j < len(out) and re.fullmatch(r"\d{1,4}", out[j].strip()):
                j += 1
            if j - i >= 3:
                for k in range(i, j):
                    out[k] = ""
            i = j
        else:
            i += 1
    # R3：目录点线行 → 列表项（硬独立）
    for i, s in enumerate(out):
        st = s.strip()
        if st.startswith(("\x01", "\x02")):
            continue  # 评审 Critical：已由 R1 标记/已改写的行跳过，防 \x01 泄漏进列表项
        m = _BOOK_TOC_RE.match(st)
        if m:
            title = re.sub(r"\s{2,}", " ", m.group("title")).strip()
            out[i] = f"\x02- {title} \u00b7 {m.group('pg')}"
    # R4：图表题注行 → 编号加粗 + 硬独立段（不依赖元数据；已标记行跳过）
    for i, s in enumerate(out):
        st = s.strip()
        if st.startswith(("\x01", "\x02")):
            continue
        m = _BOOK_CAP_RE.match(st)
        if m:
            rest = m.group("rest").strip()
            # 题注无句末标点；以句号等结尾的是正文叙述句（如“图 3-2 展示的是…”），不改
            if rest and rest[-1] in "。！？；":
                continue
            out[i] = f"\x02**{m.group('no')}** {rest}"
    return "\n".join(out)


# ---------------------------------------------------------------- PDF 内嵌图片提取（2026-10-01 文本层路径插图）

def _mat_mul(m1, m2):
    """PDF 行向量约定矩阵乘法 [a,b,c,d,e,f]：返回 m1×m2（m1 先作用于单元空间）。"""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (a1 * a2 + b1 * c2, a1 * b2 + b1 * d2,
            c1 * a2 + d1 * c2, c1 * b2 + d1 * d2,
            e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2)


def _cs_name(x) -> str:
    """pypdf 6.x 内容流操作符/名字对象可能是 bytes（如 b'Do'），统一归一为 str。"""
    return x.decode("latin-1") if isinstance(x, (bytes, bytearray)) else str(x)


def _walk_image_events(cs, resources, ctm, depth, events, seen_ids):
    """遍历内容流，跟踪 q/Q/cm 栈，收集图片放置事件 (xobj, top_y, 缩放宽a, 缩放高d)；Form 递归。"""
    from pypdf.generic import ContentStream
    stack = []
    cur = ctm
    for operands, operator in cs.operations:
        op = _cs_name(operator)
        if op == "q":
            stack.append(cur)
        elif op == "Q":
            if stack:
                cur = stack.pop()
        elif op == "cm" and len(operands) == 6:
            try:
                cur = _mat_mul(tuple(float(x) for x in operands), cur)
            except (TypeError, ValueError):
                pass
        elif op == "Do" and operands:
            name = _cs_name(operands[-1])
            if not name.startswith("/"):
                name = "/" + name
            try:
                xobj = resources["/XObject"][name].get_object()
            except (KeyError, TypeError):
                continue
            if xobj is None:
                continue
            subtype = str(xobj.get("/Subtype") or "")
            if subtype == "/Image":
                a, b, c, d, e, f = cur
                if id(xobj) not in seen_ids:      # 同一图多次放置只取首次
                    seen_ids.add(id(xobj))
                    events.append((xobj, b + d + f, abs(a), abs(d)))
            elif subtype == "/Form" and depth < 4:
                child_res = xobj.get("/Resources") or resources
                try:
                    _walk_image_events(ContentStream(xobj, xobj),
                                       child_res, cur, depth + 1, events, seen_ids)
                except Exception:  # noqa: BLE001 单页解析失败不致命，调用方兜底
                    pass


def _cmyk_img_to_rgb(img) -> "object":
    """CMYK/YCCK 图像 → RGB 图像；近黑图仅当反相后更亮才四通道复原（DCT/位图共用口径）。

    护栏（评审 M1/m1）：合法暗图（夜空/黑板类 K 通道占重）反相后不会更亮，
    保持直接转换结果；只有 Adobe 反相存储的"0=满墨"图才触发复原。
    """
    from PIL import Image, ImageStat
    rgb = img.convert("RGB")
    if max(ImageStat.Stat(rgb).mean) < 60:  # 直接转换近黑 → 疑似反相存储
        inv = Image.merge("CMYK", tuple(ch.point(lambda v: 255 - v)
                                        for ch in img.split()))
        cand = inv.convert("RGB")
        if max(ImageStat.Stat(cand).mean) > max(ImageStat.Stat(rgb).mean):
            return cand
    return rgb


def _cmyk_jpeg_to_rgb(data: bytes) -> bytes:
    """CMYK/YCCK JPEG 转 RGB JPEG 字节（2026-11-04 黑图修复）。

    书籍排版 PDF（Adobe 导出）内嵌 CMYK JPEG 常按"0=满墨"反相存储且 APP14 错标
    YCCK，浏览器不支持 CMYK JPEG、PIL 直接转换也得黑图；复原判据见 _cmyk_img_to_rgb。
    """
    from io import BytesIO
    from PIL import Image
    img = Image.open(BytesIO(data))
    if img.mode not in ("CMYK", "YCCK"):
        return data
    rgb = _cmyk_img_to_rgb(img)
    out = BytesIO()
    rgb.save(out, format="JPEG", quality=90)
    return out.getvalue()


def _save_pdf_image(xob: object, att_dir: Path, base_name: str) -> str | None:
    """解码单张内嵌图存附件目录，返回文件名；不支持的编码返回 None。

    落盘一律浏览器可显示的色彩空间：CMYK/YCCK 图转 RGB（2026-11-04 黑图修复）。
    """
    try:
        from PIL import Image
        filt = str(xob.get("/Filter") or "")  # noqa: SLF001
        w, h = int(xob["/Width"]), int(xob["/Height"])
        att_dir.mkdir(parents=True, exist_ok=True)
        try:
            data = xob.get_data(apply_predictor=True)  # 处理 PNG 预测器
        except TypeError:
            data = xob.get_data()
        if "DCTDecode" in filt:
            name = base_name + ".jpg"
            cs_dct = str(xob.get("/ColorSpace") or "")
            if "CMYK" in cs_dct.upper() or "YCCK" in cs_dct.upper():
                data = _cmyk_jpeg_to_rgb(data)
            else:  # 未标 CMYK 也按流内容兜底判定（本书实测 ColorSpace 与流不一致）
                try:
                    with Image.open(io.BytesIO(data)) as _probe:
                        _pmode = _probe.mode
                    if _pmode in ("CMYK", "YCCK"):
                        data = _cmyk_jpeg_to_rgb(data)
                except Exception as e:  # noqa: BLE001 探测失败透传，但留痕可追（评审 m2）
                    log.log("import", "pdf_dct_probe_failed", "warn",
                            {"base": base_name, "err": str(e)[:120]})
            (att_dir / name).write_bytes(data)
            return name
        if "JPXDecode" in filt:
            # JPEG2000 浏览器不支持，用 PIL 转 PNG（2026-10-04 修复图片不可见）
            from io import BytesIO
            img = Image.open(BytesIO(data))
            if img.mode not in ("RGB", "RGBA", "L", "LA"):
                img = img.convert("RGB")
            name = base_name + ".png"
            img.save(att_dir / name)
            return name
        cs_obj = xob.get("/ColorSpace")
        cs_obj = cs_obj.get_object() if hasattr(cs_obj, "get_object") else cs_obj
        cs_s = str(cs_obj)
        if cs_s.startswith("[") or "ICCBased" in cs_s:   # ICC 数组：按通道数推模式
            n = int((cs_obj[1].get_object() if "[" in cs_s else cs_obj).get("/N", 3)) if hasattr(cs_obj, "__getitem__") else 3
            mode = {1: "L", 3: "RGB", 4: "CMYK"}.get(n)
        elif "Gray" in cs_s:
            mode = "L"
        elif "RGB" in cs_s:
            mode = "RGB"
        elif "CMYK" in cs_s:
            mode = "CMYK"
        else:
            return None
        if mode is None or int(xob.get("/BitsPerComponent", 8)) != 8:
            return None
        img = Image.frombytes(mode, (w, h), data)
        if mode == "CMYK":  # PIL 存不了 CMYK PNG 且浏览器不显示 → 转 RGB（同 DCT 口径，评审 M1）
            img = _cmyk_img_to_rgb(img)
        name = base_name + ".png"
        img.save(att_dir / name)
        return name
    except Exception as e:  # noqa: BLE001 单图失败不影响正文与其他图
        log.log_error("import", "pdf_image_save_failed", e, {"base": base_name})
        return None


def _pdf_img_noise(xob: object) -> bool:
    """噪声过滤：小尺寸图标/头像；近似正方形大图（公众号二维码/名片图，打印页广告位特征）。

    总开关 PDF_IMG_NOISE_FILTER=False 时一律不过滤（用户 2026-10-01 确认保留所有内嵌图）。
    """
    if not PDF_IMG_NOISE_FILTER:
        return False
    try:
        w, h = int(xob["/Width"]), int(xob["/Height"])
    except (KeyError, ValueError, TypeError):
        return True
    if min(w, h) < PDF_IMG_MIN_SIDE:
        return True
    return 0.9 <= w / h <= 1.11 and min(w, h) >= PDF_IMG_QR_MIN


# ---------------------------------------------------------------- PDF worker

def start_pdf_task(task_id: str, user_id: str, pdf_path: Path, target_md: Path) -> None:
    """启动 daemon 线程执行全流程；立即返回。pdf_path 为已落附件目录的原件（保留不删）。"""
    t = threading.Thread(
        target=_pdf_worker, args=(task_id, user_id, pdf_path, target_md), daemon=True,
        name=f"import-pdf-{task_id}",
    )
    t.start()


def _clean_surrogates(s: str) -> str:
    r"""清洗 PDF 文本层提取出的未配对代理字符（2026-11-02 修复《测试.pdf》转换报错）。

    部分 PDF 数学字体的 ToUnicode CMap 把增补平面码位写成 UTF-16 代理位，pypdf 按码点
    拼接后可能产出孤立 \udXXX；后续 write_text/入库按 utf-8 严格编码即抛
    "surrogates not allowed"，整个转换任务 failed。策略：utf-16 往返——相邻高低代理
    重组为真实增补字符（不丢字），天然孤立代理替换为 \ufffd，正常文本零 diff。
    只在提取源头清洗（调用点：_extract_layer_blocks 的 txt、OCR/入库带兑底），
    不逐 visitor 片段清洗：代理位若跨 run 边界，碎片级清洗会把本可成对的代理各变
    \ufffd，与整页 txt 清洗结果分叉，导致行元数据对齐失配（评审 m2）。
    """
    if not s or not _SURROGATE_RE.search(s):
        return s
    s = _SURR_GAP_RE.sub(lambda m: m.group(1) + m.group(2), s)
    return s.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')


# ---------------------------------------------------------------- 分数版式还原（2026-11-02 二段，用户裁定转 LaTeX）

_FRAC_PART_MAX_LEN = 12        # 分子/分母候选行最大字符数（分数部件是短行，正文行长≫此值）
_FRAC_DY_MIN_PT = 5.0          # 堆叠间距绝对下限 pt（排除同一视觉行的上标/基线碎片）
_FRAC_R_LO = 0.85              # dy/字号下限：真实堆叠实测 0.92–1.65（《测试.pdf》全页扫描）
_FRAC_R_HI = 1.75              # dy/字号上限：正常换行 dy/fs≈2.3+，同行碎片≤0.6，均由此窗口排除
_FRAC_DX_MIN = 10.0            # 水平中心对齐最小容差 pt（双栏错位实测 dx≥11.5，真分数≤9.7）
# 分数部件白名单：数字/字母/运算符/数学斜体增补字符/乱码占位（无等号、无 CJK/全角标点；
# 评审 W2：剔除 {} 与反引号——不配对花括号会破坏 $\frac$ 定界结构，部件行本不需要它们）
_FRAC_OK_RE = re.compile("^[\\s\\dA-Za-z.,()\\[\\]|+\\-\u2212\u2213*/\u00d7\u00f7\u00b1\u221a^_<>\u2032\u2033\ufffd"
                         "\U0001D400-\U0001D7FF\ufe63\u2011]+$")
_FRAC_HAS_CONTENT_RE = re.compile("[\\dA-Za-z\ufffd\U0001D400-\U0001D7FF]")


def _frac_part_ok(t: str) -> bool:
    """分子/分母候选行：短、纯数学白名单字符、至少含一个字母/数字/增补字符。"""
    return (bool(t) and len(t) <= _FRAC_PART_MAX_LEN
            and bool(_FRAC_OK_RE.match(t)) and bool(_FRAC_HAS_CONTENT_RE.search(t)))


def _content_chars(s: str) -> int:
    """正文字符数（字母/数字/CJK/增补平面，排除 \ufffd 占位）：重建守卫的守恒度量。"""
    return sum(1 for c in s if (c.isalnum() and ord(c) > 32) or 0x4E00 <= ord(c) <= 0x9FFF)


# 文本层乱码门槛（2026-11-02 三段，用户裁定：乱码文档整份自动回落 Paddle OCR）：
# 真机定标——《测试.pdf》文本层 3477 字符含 57 个 \ufffd（1.87%，同文件 OCR 零乱码+40 个 LaTeX 分数）；
# 对照《大书.pdf》69917 字符 0 乱码。双口径防误杀：绝对数≥ 20 且占比≥ 0.5% 才判不可用
# （大文档零星乱码仍属可用，不白耗远端额度）。
_TEXT_LAYER_BAD_MIN = 20
_TEXT_LAYER_BAD_RATIO = 0.005


def _text_layer_garbled(md_text: str) -> bool:
    """文本层产物乱码率是否过门槛（命中→调用方弃文本层、整份回落 OCR）。"""
    if not md_text:
        return False
    bad = md_text.count("\ufffd")
    if bad < _TEXT_LAYER_BAD_MIN:
        return False
    nonspace = sum(1 for c in md_text if not c.isspace())
    return bad / max(nonspace, 1) >= _TEXT_LAYER_BAD_RATIO


# Paddle OCR 公式定界收口（2026-11-03 预览显示源码修复）：OCR 产物风格是 `$ \frac{a}{x} $`
# 双侧带空格（《测试_3.md》实测 98 处），而 md_render.js 行内口径要求 $ 后首字符非空格
# （货币防误判）→ 整篇公式不匹配显示源码。在输出侧收口（一处改动全渲染点受益，
# 与 error_analyze「定界保底」同侧同构）。
# 两侧只吃水平空白 [ \t]（用 \s 会把 `$$\n` 块级换行误当行内空格收口，破坏跨行 $$ 结构）。
# 评审 W1（二轮）：开 $ 前若紧贴任何 ASCII 可见字符（除空白/换行/中文全角），它都可能是
# 上一公式的闭合定界而非开定界——拒配整个集合 [!-~] 去掉 $ 本身（$ 要放行，否则 `$$ x $$`
# 内层不收口）。Paddle 风格 `$ x $` 开 $ 前恒为空格或全角标点，此口径零漏；而 `$\frac{1}{2}$ and $
#  x $` 类混排不再被闭合 $ 错配吞掉后面的真公式。用 lookbehind 在引擎层拒配（而非 sub 内跳过：
# 跳过仍会消耗匹配，把后面的真公式 `$ y $` 吃掉造成配对丢失），另围栏/行内代码段整段不参与收口。
_OCR_MATH_LOOKBEHIND = r"(?<![!-#%-~])"
_OCR_MATH_INLINE_RE = re.compile(
    _OCR_MATH_LOOKBEHIND + r"\$([ \t]+[^$\n]+?[ \t]+|[ \t]+[^$\n]+?|[^$\n]+?[ \t]+)\$")
_OCR_MATH_CJK_RE = re.compile("[\u4e00-\u9fff]")
# 代码段隔离（与 md_render.js protect 同口径）：奇数下标段原样保留
_MD_CODE_SPLIT_RE = re.compile(r"(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`)")


# 数字守卫的数学痕迹线索（与 md_render.js 货币规则同口径，2026-11-13 收紧）：
# 数字开头但含 _ ^ { } \ = 的是真公式（如 "$ 2e_i $"），应收口；纯数字才按货币不动
_OCR_MATH_TRACE_RE = re.compile(r"[_\^{}\\=]")


def _normalize_ocr_math_delims(md: str) -> str:
    """`$ … $` 内层空格收口为 `$…$`；守卫宁漏不错包：体空/体首数字且无数学痕迹（货币语境）/
    体含 CJK 均不动；数字开头但含数学痕迹（$ 2e_i $）照常收口；`$$…$$` 块级结构不破坏
    （外层 $ 不参与匹配，收口后仍成对）；围栏/行内代码段整段跳过。迭代至收敛（真实《测试_3.md》实测单轮因 $ 配对错位
    仍有 2 处残留，二轮才稳）；每轮只减空格单调必终止，上限 8 轮防理论病态输入，
    耗尽仍变化则告警（评审 I3）。"""

    def _fix(m):
        body = m.group(1).strip()
        if not body or _OCR_MATH_CJK_RE.search(body):
            return m.group(0)
        if body[0].isdigit() and not _OCR_MATH_TRACE_RE.search(body):
            return m.group(0)  # 纯数字无线索：货币语境保留原文
        return f"${body}$"

    def _norm_seg(seg: str) -> str:
        out = seg
        for _ in range(8):
            nxt = _OCR_MATH_INLINE_RE.sub(_fix, out)
            if nxt == out:
                return out
            out = nxt
        log.log("import", "ocr_math_delim_unconverged", "warn", {"chars": len(seg)})
        return out

    segs = _MD_CODE_SPLIT_RE.split(md)
    return "".join(s if i % 2 == 1 else _norm_seg(s) for i, s in enumerate(segs))


def _recover_fractions(txt: str, rows: list[list]) -> str | None:
    """垂直堆叠的分子/分母短行对 → 整行替换为 $\\frac{分子}{分母}$（用户裁定：KaTeX 可渲染）。

    输入 txt 为整页 extract_text 代理清洗后的文本（守恒守卫度量基准），rows 来自
    _build_font_lines（含坐标/字号/x 跨度）。返回 None 表示无分数对——
    调用方保留原 extract_text 文本（普通文档零 diff）。命中时返回由 rows 重建的页文本：
    真实数学 PDF 里 pypdf 把分子/分母与相邻栏正文粘成同一 txt 行（《测试.pdf》实锤：
    rows=182 vs txt=75，行级 txt 替换不可行），rows 顺序=内容流顺序，重建仅多行拆分、
    不改字符序列，后续 postprocess 段落重排会重新聚合。已知代价：rows 粒度比
    extract_text 更细，正文段落略碎（实测相邻行 y 差不落在 0–2.5pt，无法用归并救回，
    重实现版面排序会打乱双栏阅读顺序，故接受）。
    配对判据（全页扫描实测）：分子在上分母在下；dy ≥ 5pt 且 dy/fs ∈ [0.85, 1.75]
    （fs=两侧最大代表字号，真分数 0.92–1.65，上标碎片≤0.6，正常换行≥2.3）；
    水平中心 dx ≤ max(10, 0.6×较大跨度)（同栏对齐真分数≤9.7，双栏错位≥11.5）；
    两侧都是白名单短行且字号可取。多候选按 dy 升序贪心，分子/分母各只用一次。
    仅限整文件路径调用；书籍段（with_anchors）本阶段零改动。
    """
    cands: list[tuple[int, float, float, float, float, str]] = []
    for i, rr in enumerate(rows):
        if len(rr) < 9 or rr[4] is None or rr[7] is None:
            continue
        fs = float(rr[1] or 0.0)
        if fs <= 0:
            continue
        t = _clean_surrogates(rr[0]).strip()
        if not _frac_part_ok(t):
            continue
        x0, x1 = float(rr[7]), float(rr[8]) if rr[8] is not None else float(rr[7])
        cands.append((i, float(rr[4]), x0, max(x1, x0), fs, t))
    # 候选软上限（评审 W3）：纯算式密集页候选爆炸时 O(cands²) 配对扫描失控，直接零 diff 回退
    if len(cands) < 2 or len(cands) > 400:
        return None
    full_text = "".join(_clean_surrogates(rr[0]) for rr in rows)
    pair_cands: list[tuple[float, int, int]] = []
    for ia, ya, a0, a1, fa, ta in cands:
        for ib, yb, b0, b1, fb, tb in cands:
            if ib == ia:
                continue
            dy = ya - yb
            if dy < _FRAC_DY_MIN_PT:
                continue
            if not (_FRAC_R_LO * max(fa, fb) <= dy <= _FRAC_R_HI * max(fa, fb)):
                continue
            ca, cb = (a0 + a1) / 2, (b0 + b1) / 2
            if abs(ca - cb) > max(_FRAC_DX_MIN, 0.6 * max(a1 - a0, b1 - b0)):
                continue
            pair_cands.append((dy, ia, ib))
    pair_cands.sort()
    used: set[int] = set()
    pairs: dict[int, int] = {}
    for _dy, ia, ib in pair_cands:
        if ia in used or ib in used:
            continue
        used.add(ia)
        used.add(ib)
        pairs[ia] = ib
    if not pairs:
        return None
    drop = set(pairs.values())
    # 守恒守卫：rows 重建产物正文字符数不得少于原 txt（visitor 漏采文本时重建会丢正文，
    # 宁缺勿滥保留原文）；同源时两者相等，不触发
    if _content_chars(full_text) < _content_chars(txt):
        log.log("import", "pdf_frac_lossy_fallback", "warn",
                {"rebuilt_chars": _content_chars(full_text), "txt_chars": _content_chars(txt)})
        return None
    out_lines: list[str] = []
    for i, rr in enumerate(rows):
        if i in drop:
            continue
        if i in pairs:
            out_lines.append("$\\frac{%s}{%s}$" % (_clean_surrogates(rr[0]).strip(),
                                                   _clean_surrogates(rows[pairs[i]][0]).strip()))
        else:
            out_lines.append(_clean_surrogates(rr[0]))
    log.log("import", "pdf_frac_recovered", "success", {"pairs": len(pairs)})
    return "\n".join(out_lines)


def _extract_layer_blocks(reader, att_dir: Path | None, task_id: str, start_idx: int, end_idx: int,
                          with_font_meta: bool = False):
    """按页索引范围 [start_idx, end_idx)（0-based）逐页提取原始文本层（含 \x00IMG 标记）。

    返回 (blocks, images_map)：blocks=[(abs_pno0, raw_text[, font_meta])]，images_map={序号: 附件文件名}。
    2026-10-04 从 extract_pdf_text_layer 抽公共核心，供整文件与小 PDF 段路径共用（不重复图片交织逻辑）。
    2026-10-07 PDF④书籍段：with_font_meta=True 时每 block 追加行级字体元数据（真实字号=fs×|tm0×cm0|，
    本书类扫描转换 PDF 的 fs 参数恒为 1，须从 tm 缩放还原），供 tidy_book_text 标题/页眉判定。
    """
    from pypdf.generic import ContentStream
    blocks: list = []
    images_map: dict[int, str] = {}
    img_seq = 0
    n_pages = len(reader.pages)
    for pno in range(max(0, start_idx), min(n_pages, end_idx)):
        pg = reader.pages[pno]
        run_ys: list[float] = []
        frags: list[tuple[float, str, float, str]] = []

        def vt(text, cm, tm, fd, fs, _ys=run_ys, _fr=frags):
            # 页面真实 y = 文本空间 y 经 CTM 变换（行向量约定：tm[5]*cm[3]+cm[5]）
            try:
                y = float(tm[5]) * float(cm[3]) + float(cm[5])
            except (TypeError, ValueError, IndexError):
                y = 0.0
            _ys.append(y)
            if text:
                # 片段坐标/字号常采（整文件路径分数堆叠检测需要 x/y/fs；字体名仅书籍清洗用）
                try:
                    real_x = float(tm[4]) * float(cm[0]) + float(cm[4])
                except (TypeError, ValueError, IndexError):
                    real_x = 0.0
                try:
                    real_fs = float(fs or 0) * abs(float(tm[0]) * float(cm[0]))
                except (TypeError, ValueError, IndexError):
                    real_fs = 0.0
                if with_font_meta:
                    try:
                        base = str((fd or {}).get("/BaseFont", "") or "")
                    except Exception:  # noqa: BLE001
                        base = ""
                else:
                    base = ""
                _fr.append((y, real_x, text, real_fs, base))

        txt = _clean_surrogates((pg.extract_text(visitor_text=vt) or "").strip())
        if not txt:
            continue
        if not with_font_meta:
            # 整文件路径：垂直堆叠的分子/分母短行还原为 $\frac$（命中才用 rows 重建，否则零 diff）
            rebuilt = _recover_fractions(txt, _build_font_lines(frags))
            if rebuilt is not None:
                txt = rebuilt
        if att_dir is not None and task_id:
            events: list = []
            try:
                cs = ContentStream(pg["/Contents"].get_object(), pg)
                _walk_image_events(cs, pg["/Resources"], (1, 0, 0, 1, 0, 0), 0, events, set())
            except Exception as e:  # noqa: BLE001
                log.log_error("import", "pdf_img_events_failed", e, {"page": pno})
                events = []
            events = [(y, x) for (x, y, _a, _d) in events if not _pdf_img_noise(x)]
            if events:
                lines = txt.split("\n")
                # 文本 run 的 y 降序分桶（2pt 合并同一行），用比例秩把图插到最近行前
                buckets: list[float] = []
                for y in sorted(run_ys, reverse=True):
                    if not buckets or abs(buckets[-1] - y) > 2.0:
                        buckets.append(y)
                B = len(buckets)
                ok = B >= max(3, len(lines) // 4)
                if not ok:
                    log.log("import", "pdf_img_pos_fallback", "warn",
                            {"page": pno, "lines": len(lines), "buckets": B})
                slots: dict[int, list[str]] = {}

                def emit(xobj, idx):
                    nonlocal img_seq
                    img_seq += 1
                    fname = _save_pdf_image(xobj, att_dir, f"img_{task_id}_{pno}_{img_seq}")
                    if fname:
                        images_map[img_seq] = fname
                        slots.setdefault(idx, []).append(f"\x00IMG{img_seq}")
                    else:
                        img_seq -= 1

                for top_y, xobj in sorted(events, key=lambda t: -t[0]):
                    if ok:
                        rank = sum(1 for by in buckets if by > top_y + 2.0)
                        idx = min(len(lines), round(rank * len(lines) / B))
                    else:
                        idx = len(lines)          # 兜底：页尾追加，不失败整单
                    emit(xobj, idx)
                markers: list[str] = []
                for i, line in enumerate(lines):
                    markers.extend(slots.pop(i, []))
                    markers.append(line)
                for extra in slots.values():
                    markers.extend(extra)
                txt = "\n".join(markers)
        if with_font_meta:
            try:
                ph = float(pg.mediabox.height)
            except (TypeError, ValueError, AttributeError):
                ph = 0.0
            # 携带原始 frags：图片标记插行后行元数据无法对齐，由调用方基于 frags 构建并先行 tidy
            blocks.append((pno, txt, frags, ph))
        else:
            blocks.append((pno, txt))
    return blocks, images_map


def _build_font_lines(frags: list[tuple]) -> list[list]:
    """visitor 片段序列 → 行级字体元数据 [[文本, 代表字号, 主字体名, 行首 x, 行 y], ...]（y 降序=阅读顺序）。

    行切分与 pypdf extract_text 换行同源：行尾注入的纯 '\n' 片段自成一行，其余片段内嵌 \n
    或 y 跳变 >2pt 均切行，故展开后行数与 txt.split("\n") 对齐（调用方以行数相等为应用前提，
    不一致保守回退无元数据清洗）。代表字号=行内非空片段最大 fs；主字体名=行内 fs 加权最多字体；
    第 6 字段 hei_fs=行内黑体/粗体族片段的最大字号（正文标题汉字是黑体但空格 run 属 Arial，
    主导字体被空格抢走时由此字段兜底，2026-10-04 正文页探针实变）；
    第 7 字段=黑体片段携带的汉字数占行内全部汉字数的比例（评审 Warning：仅个别内联黑体强调
    的正文短句覆盖率低，兜底判定需覆盖率≥0.5；真实标题汉字几乎全黑体，拉丁/数字不计入分母，
    无汉字行比例记 0——R1 本身要求行含 CJK，不影响判定）；
    第 8/9 字段 x_min/x_max=行内非空片段的水平起止坐标（分数堆叠检测 _recover_fractions 用，
    2026-11-02 追加式扩展，既有消费方按索引 0..6 访问不受影响）。
    """
    import collections
    rows: list[list] = []          # [行文本, 首片段 x, 首片段 y, [(fs, base)], x_min, x_max]
    cur_t, cur_frags = "", []
    cur_x = cur_y = None
    cur_xmin = cur_xmax = None
    last_y = None

    def flush():
        nonlocal cur_t, cur_frags, cur_x, cur_y, last_y, cur_xmin, cur_xmax
        if cur_t.strip() or "\n" in cur_t:
            # 行尾内嵌 \n（pypdf 附加在末 run 上）只表示结束，不生成额外空行；
            # 真空行由独立 '\n' 片段分支占位，与 txt.split("\n") 的换行总数一一对应
            pieces = cur_t.split("\n")
            if len(pieces) > 1 and pieces[-1] == "":
                pieces = pieces[:-1]
            for i, pc in enumerate(pieces):
                rows.append([pc, cur_x if i == 0 else None, cur_y if i == 0 else None,
                             cur_frags if i == 0 else [],
                             cur_xmin if i == 0 else None, cur_xmax if i == 0 else None])
        cur_t, cur_frags, cur_x, cur_y, last_y = "", [], None, None, None
        cur_xmin = cur_xmax = None

    for y, x, text, fs, base in frags:
        if text == "\n" and cur_t:
            # pypdf 行尾注入的换行符：自带坐标不可靠（常为 0,0 重置点），只封行不带坐标
            cur_t += "\n"
            flush()
            continue
        if text == "\n":
            # 行首即换行（空行）：自成一行占位（6 元素与 flush 同构，评审 C1：
            # 缺 x_min/x_max 位会被 L953 六字段解包炸穿整条文本层路径回落 OCR）
            rows.append(["", None, None, [], None, None])
            continue
        if last_y is not None and abs(y - last_y) > 2.0 and cur_t:
            flush()
        if cur_x is None:
            cur_x, cur_y = x, y
        cur_t += text
        if text.strip():
            cur_frags.append((fs, base, text.strip()))
            if cur_xmin is None:
                cur_xmin = cur_xmax = x
            else:
                cur_xmin, cur_xmax = min(cur_xmin, x), max(cur_xmax, x)
        last_y = y
    flush()
    out: list[list] = []
    for rt, rx, ry, fr, rmin, rmax in rows:
        rep_fs = max((f for f, _b, _t in fr), default=0.0)
        w: collections.Counter = collections.Counter()
        hei_fs = 0.0
        hei_cjk = tot_cjk = 0
        for f, b, t in fr:
            w[b] += f
            n_cjk = len(_CJK_RE.findall(t))
            tot_cjk += n_cjk
            if any(tok in b.lower() for tok in _HEI_FONT_TOKENS):
                hei_fs = max(hei_fs, f)
                hei_cjk += n_cjk
        dom = w.most_common(1)[0][0] if w else ""
        ratio = hei_cjk / tot_cjk if tot_cjk else 0.0
        out.append([rt, rep_fs, dom, rx, ry, hei_fs, round(ratio, 3), rmin, rmax])
    return out


def extract_pdf_text_layer(pdf_path: Path, att_dir: Path | None = None, task_id: str = "",
                           page_from: int | None = None, page_to: int | None = None,
                           with_anchors: bool = False, reader=None) -> tuple[str | None, int]:
    """文本层优先（2026-10-01）：网页打印导出 PDF 内嵌完整文本，视觉 OCR 对超长单页大幅降采样会严重丢字。

    2026-10-04 大PDF分段：新增页码范围（page_from/page_to 为 1-based 闭区间，None=全文）与锚点开关。
    返回契约改为 `(text, non_empty_page_count)`：
      - with_anchors=False（≤20 页旧路径）：行为与原实现一致，text 为清洗后全文或 None（文本层不足），
        non_empty_page_count 供旧调用忽略；产物形态零 diff；
      - with_anchors=True（书籍段路径）：逐页独立清洗后拼 `<!-- llpage:N -->`，text 为带锚点段文本，
        non_empty_page_count = 清洗后非空页数（供覆盖率门槛判定）。
    reader 可外部传入（整书 worker 一次打开多次复用，审核 P1-4）；为 None 时自行打开。
    """
    own_reader = reader is None
    try:
        if own_reader:
            from pypdf import PdfReader
            reader = PdfReader(str(pdf_path))
        start_idx = 0 if page_from is None else page_from - 1
        end_idx = 10 ** 9 if page_to is None else page_to   # range 右开，page_to 闭
        blocks, images_map = _extract_layer_blocks(reader, att_dir, task_id, start_idx, end_idx,
                                                    with_font_meta=with_anchors)
        if with_anchors:
            parts: list[str] = []
            non_empty = 0
            for pno0, txt, frags, ph in blocks:
                tidied = tidy_book_text(txt, _build_font_lines(frags), ph)
                seg = postprocess_pdf_text_layer(tidied, images=images_map)
                if seg.strip():
                    parts.append(f"<!-- llpage:{pno0 + 1} -->\n{seg}")
                    non_empty += 1
            return ("\n\n".join(parts), non_empty)
        # 整文件旧语义：全文一次性清洗，阀值判据不变
        text = "\n\n".join(x for _, x in blocks if x.strip())
        if len(text) >= PDF_TEXT_MIN_CHARS:
            return (postprocess_pdf_text_layer(text, images=images_map), sum(1 for _, x in blocks if x.strip()))
        return (None, sum(1 for _, x in blocks if x.strip()))
    except Exception as e:  # noqa: BLE001 解析失败不致命，回落 OCR
        log.log_error("import", "pdf_text_layer_failed", e, {"pdf": pdf_path.name})
        return (None, 0)
    finally:
        if own_reader and reader is not None:
            try:
                reader.close()
            except Exception:  # noqa: BLE001
                pass


def _pdf_worker(task_id: str, user_id: str, pdf_path: Path, target_md: Path) -> None:
    try:
        update_task(task_id, status="running")
        # 逐页零丢失（2026-11-17 用户裁定：任何页的文字/图片都不许丢）：
        # 文本层页保留原文，扫描/水印页逐页补 OCR，按原页序合并（pdf_hybrid_convert）
        md_text = pdf_hybrid_convert(pdf_path, target_md.parent / ATTACH_DIR_NAME, task_id)
        if not md_text.strip():
            raise paddle.PaddleDocError("PDF 无有效内容（可能为空白文档）")
        target_md.parent.mkdir(parents=True, exist_ok=True)
        target_md.write_text(md_text, encoding="utf-8")
        # 评审 MF-1：入库失败不得报假 done（笔记面板看不到正文=业务未完成）
        if sync_note_content(user_id, target_md, md_text):
            update_task(task_id, status="done", error="")
            log.log("import", "pdf_task_done", "success", {"task": task_id, "md": target_md.name})
        else:
            update_task(task_id, status="failed",
                        error="文件已落盘但正文入库失败，笔记面板不可见，请删除后重新导入")
            log.log_error("import", "pdf_task_db_sync_failed", "upsert_note_content failed", {"task": task_id})
    except Exception as e:  # noqa: BLE001
        update_task(task_id, status="failed", error=str(e)[:300])
        log.log_error("import", "pdf_task_failed", e, {"task": task_id})
        # 失败时清掉上传预占的空 .md（O-2 遗留），避免用户看到空笔记；原件不动
        try:
            if target_md.exists() and target_md.stat().st_size == 0:
                target_md.unlink()
        except OSError:
            pass


def sync_note_content(user_id: str, md_path: Path, content: str) -> bool:
    """MF-5：任何写 .md 都必须同步正文入库（与 PUT /api/vault/rawfile 语义一致）。

    公开函数：routes 层 MD/TXT 直落与 worker 共用同一入库路径。
    返回是否入库成功（评审 MF-1：调用方据此区分 done/failed，不得报假成功）。
    """
    # 入库前兑底：孤立代理字符无法 utf-8 编码入 PG，一律在出口清洗（评审 m5）
    content = _clean_surrogates(content)
    try:
        from routes_knowledge import get_kms
        r = get_kms().upsert_note_content(user_id, str(md_path), content)
        if r.get("error"):
            log.log_error("import", "note_db_sync_failed", r["error"], {"path": md_path.name})
            return False
        return True
    except Exception as e:  # noqa: BLE001 入库失败不抛，反馈给调用方降级处理
        log.log_error("import", "note_db_sync_failed", e, {"path": md_path.name})
        return False


def _jsonl_to_markdown(jsonl_text: str, att_dir: Path, task_id: str,
                       page_from: int = 1, with_anchors: bool = False) -> str:
    """JSONL → 完整 Markdown。

    结构（评审优化项 3/4）：逐行 × 逐 result.layoutParsingResults[] 两级循环；
    markdown.images = {MD内相对路径: 可下载URL}，图片下载重命名为
    img_<task>_<页>_<序><ext> 存附件目录，并把 MD 中引用（原样 + URL 编码变体）替换。

    2026-10-04 大PDF分段（审核 P1-6）：with_anchors=True 时每页块前注 `<!-- llpage:page_from+局部页序 -->`，
    使 OCR 段与文本层段同构；page_from 为该段起始物理页（1-based）。默认 with_anchors=False 保持整文件产物零 diff。
    """
    att_dir.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    page = 0
    bad_lines = 0
    for line in jsonl_text.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:  # 评审 O-3：单行畸形不毁整篇，跳过并计数
            bad_lines += 1
            continue
        res_list = ((obj.get("result") or {}).get("layoutParsingResults")) or []
        for res in res_list:
            md_block = res.get("markdown") or {}
            md = md_block.get("text") or ""
            for idx, (rel_key, img_url) in enumerate((md_block.get("images") or {}).items()):
                new_name = _save_remote_image(img_url, att_dir, task_id, page, idx, rel_key)
                if new_name is None:
                    continue  # 单图失败：保留原引用（渲染占位），不 abort 整任务
                ref = f"{ATTACH_DIR_NAME}/{new_name}"
                for variant in {rel_key, quote(rel_key), rel_key.lstrip("./"), quote(rel_key.lstrip("./"))}:
                    md = md.replace(variant, ref)
            if with_anchors:
                parts.append(f"<!-- llpage:{page_from + page} -->\n{md}")
            else:
                parts.append(md)
            page += 1
    if bad_lines:
        log.log("import", "jsonl_partial_skip", "warn", {"task": task_id, "bad_lines": bad_lines})
    # 兑底：json.loads 会把远端返回里的 \udXXX 转义直接反序列化为孤立代理（评审 m5）
    # 出口再做公式定界收口：Paddle `$ x $` 风格→`$x$`，否则前端 KaTeX 不认、预览显示源码
    return _normalize_ocr_math_delims(_clean_surrogates("\n\n".join(parts)))


def _save_remote_image(img_url: str, att_dir: Path, task_id: str, page: int, idx: int, rel_key: str) -> str | None:
    """下载单张切图到附件目录，返回本地文件名；失败返回 None（记录日志）。

    评审 O-1：仅 https、不跟随重定向、拒绝回环/私网/链路本地 IP 字面量与 localhost（SSRF 加固，
    主机校验逻辑与 URL 导入共用 is_safe_http_url）。
    """
    try:
        u = str(img_url)
        if not is_safe_http_url(u, allow_http=False):
            return None
        ext = Path(rel_key).suffix.lower()
        if ext not in _ALLOWED_IMG_EXT:
            ext = ".png"
        name = f"img_{task_id}_{page}_{idx}{ext}"
        resp = requests.get(img_url, timeout=60, allow_redirects=False)
        resp.raise_for_status()
        (att_dir / name).write_bytes(resp.content)
        return name
    except Exception as e:  # noqa: BLE001
        log.log_error("import", "image_download_failed", e, {"url": str(img_url)[:120]})
        return None


# ---------------------------------------------------------------- 公共：URL 安全校验（第七轮追加需求抽公共）

def is_safe_http_url(u: str, allow_http: bool = False) -> bool:
    """SSRF 护栏：协议白名单 + 拒内网/回环/链路本地/保留 IP 字面量与 localhost/.local/.internal。

    PDF 切图下载（仅 https）与 URL 导入（http/https）共用，避免两套逻辑漂移。
    """
    try:
        p = urlparse(str(u))
        schemes = ("http", "https") if allow_http else ("https",)
        if p.scheme not in schemes:
            return False
        host = (p.hostname or "").lower()
        if not host or host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
        except ValueError:
            # 2026-10-02 评审 Major：域名不得直接放行（nip.io 等泛解析可指向内网 IP）。
            # 连接前解析全部 A/AAAA 记录逐条复检，任一命中内网/回环/链路本地/保留即拒绝。
            try:
                port = p.port or (443 if p.scheme == "https" else 80)
                infos = socket.getaddrinfo(host, port)
            except OSError:
                return False
            for info in infos:
                try:
                    ip = ipaddress.ip_address(info[4][0])
                except ValueError:
                    return False
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    return False
            return True
    except (ValueError, TypeError):
        return False


def _safe_get(url: str, timeout: int, headers: dict | None = None, max_redirects: int = 5):
    """GET + 重定向逐跳 SSRF 校验（评审 R1 必改）。

    allow_redirects=True 时 requests 不会复检跳转目标，公开 URL 可 302 到内网地址
    绕过首 URL 预检；故重定向一律自己处理，每跳 Location 先过 is_safe_http_url 再跟。
    """
    resp = requests.get(url, timeout=timeout, allow_redirects=False, headers=headers)
    hops = 0
    while getattr(resp, "status_code", 200) in (301, 302, 303, 307, 308):
        loc = (getattr(resp, "headers", None) or {}).get("Location")
        if not loc:
            break  # 无 Location 的 3xx：终止跟随，交由调用方按最终响应处理
        hops += 1
        if hops > max_redirects:
            raise ValueError("链接重定向次数过多，已停止抓取")
        nxt = urljoin(getattr(resp, "url", "") or url, loc)
        if not is_safe_http_url(nxt, allow_http=True):
            raise ValueError("链接重定向指向内网/非法地址，已拒绝访问")
        resp = requests.get(nxt, timeout=timeout, allow_redirects=False, headers=headers)
    return resp


_IMG_CONTENT_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                      "image/bmp": ".bmp", "image/webp": ".webp"}


# ---------------------------------------------------------------- DOCX 转换（第七轮追加需求：纯本地路径，不耗远端额度）

def start_docx_task(task_id: str, user_id: str, docx_path: Path, target_md: Path) -> None:
    """后台线程 DOCX→MD；与 PDF 同模式：失败清理空占位，原件不动。"""
    threading.Thread(target=_docx_worker, args=(task_id, user_id, docx_path, target_md),
                     daemon=True, name=f"import-docx-{task_id}").start()


def docx_to_markdown(docx_path: Path, att_dir: Path, task_id: str) -> str:
    """mammoth（DOCX→HTML，内嵌图解码存附件）→ markdownify（HTML→MD，表格转 MD 表格）。

    已知限制：文本框/艺术字等复杂排版可能丢版式，文字与图片不丢。
    """
    import mammoth
    from markdownify import markdownify as mdfy

    seq = 0

    def _save_image(image):
        nonlocal seq
        seq += 1
        ext = _IMG_CONTENT_TYPES.get((image.content_type or "").lower()) or (
            f".{image.file_extension}" if getattr(image, "file_extension", "") else ".png")
        if ext not in _ALLOWED_IMG_EXT:
            ext = ".png"
        name = f"img_{task_id}_0_{seq}{ext}"
        att_dir.mkdir(parents=True, exist_ok=True)
        with image.open() as ih:  # mammoth Image 提供 open() 上下文，无直接 read()
            (att_dir / name).write_bytes(ih.read())
        return {"src": f"{ATTACH_DIR_NAME}/{name}"}

    with open(docx_path, "rb") as fh:
        result = mammoth.convert_to_html(fh, convert_image=mammoth.images.img_element(_save_image))
    if result.messages:
        log.log("import", "docx_mammoth_warnings", "warn",
                {"task": task_id, "n": len(result.messages)})
    md = mdfy(result.value, heading_style="ATX", bullets="-")
    md = re.sub(r"\n{3,}", "\n\n", md)
    if seq:
        log.log("import", "docx_images_saved", "success", {"task": task_id, "count": seq})
    return md.strip()


def _docx_worker(task_id: str, user_id: str, docx_path: Path, target_md: Path) -> None:
    try:
        update_task(task_id, status="running")
        md_text = docx_to_markdown(docx_path, target_md.parent / ATTACH_DIR_NAME, task_id)
        if not md_text.strip():
            raise ValueError("DOCX 无有效内容（可能为空白文档）")
        target_md.parent.mkdir(parents=True, exist_ok=True)
        target_md.write_text(md_text, encoding="utf-8")
        if sync_note_content(user_id, target_md, md_text):
            update_task(task_id, status="done", error="")
            log.log("import", "docx_task_done", "success", {"task": task_id, "md": target_md.name, "chars": len(md_text)})
        else:
            update_task(task_id, status="failed", error="文件已落盘但正文入库失败，笔记面板不可见，请删除后重新导入")
            log.log_error("import", "docx_task_db_sync_failed", "upsert_note_content failed", {"task": task_id})
    except Exception as e:  # noqa: BLE001
        update_task(task_id, status="failed", error=str(e)[:300])
        log.log_error("import", "docx_task_failed", e, {"task": task_id})
        try:  # 沿用 PDF 教训：失败不留空占位
            if target_md.exists() and target_md.stat().st_size == 0:
                target_md.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- URL 抓网页转笔记（第七轮追加需求）

URL_MIN_TEXT_CHARS = 50          # 正文下限：低于此视为纯视频页/登录墙，按失败给本地导入提示
URL_FETCH_TIMEOUT_S = 30
URL_MAX_HTML_BYTES = 20 * 1024 * 1024   # 评审 R-4：页面抓取体积上限，防异常大页打满内存
PAGE_IMG_MAX_BYTES = 20 * 1024 * 1024   # 评审 R-4：单张远程图下载体积上限
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# 微信反爬/验证页特征（命中即失败提示，不反复重试）
_URL_BLOCK_MARKS = ("当前环境异常", "完成验证后即可继续访问")
# 微信图床尺寸后缀：.../640?wx_fmt=png 是缩放版，去后缀取原图
_MMBIZ_RESIZE_RE = re.compile(r"(https://mmbiz\.qpic\.cn/.+?)/(\d{3,5})(\?wx_fmt=(\w+))?$", re.I)


def start_url_task(task_id: str, user_id: str, url: str, folder: Path) -> None:
    """后台线程抓取 URL→MD；产物文件名取文章标题（故 result_md 在 worker 内回填）。"""
    threading.Thread(target=_url_worker, args=(task_id, user_id, url, folder),
                     daemon=True, name=f"import-url-{task_id}").start()


def _decode_response_html(resp) -> str:
    """HTTP 响应→HTML 文本：服务端明确声明非 latin 系charset 时照用；否则 UTF-8 严格解码优先，
    再试探测结果与 gb18030，最后 UTF-8 replace 兜底。

    在线端到端实测（2026-10 pingcap 文档）：无 charset 声明时 requests 默认 iso-8859-1，
    直接改 apparent_encoding 仍可能被误判为 latin 系产生乱码，必须按字节优先试 UTF-8。
    """
    raw = resp.content
    declared = (resp.encoding or "").lower()
    if declared and declared not in ("iso-8859-1", "ascii", "windows-1252", "latin-1"):
        try:
            return raw.decode(declared, "replace")
        except LookupError:
            pass
    tried = ["utf-8"]
    for cand in (getattr(resp, "apparent_encoding", None) or "", "gb18030"):
        c = (cand or "").lower()
        if c and c not in tried and c not in ("iso-8859-1", "windows-1252", "latin-1", "ascii"):
            tried.append(c)
    for enc in tried:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _fetch_html(url: str) -> str:
    # 评审 R1：重定向不交 requests 自动跟（会绕过 SSRF 预检），走 _safe_get 逐跳校验
    resp = _safe_get(url, timeout=URL_FETCH_TIMEOUT_S, headers={
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    })
    resp.raise_for_status()
    if len(resp.content) > URL_MAX_HTML_BYTES:
        raise ValueError("页面内容过大（超 20MB），请改用本地导入")
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if ctype and not ctype.startswith(("text/html", "application/xhtml")):
        raise ValueError("链接不是网页（可能是文件直链），请改用本地导入")
    return _decode_response_html(resp)


def _markdownify_node(node) -> str:
    from markdownify import markdownify as mdfy
    return re.sub(r"\n{3,}", "\n\n", mdfy(str(node), heading_style="ATX", bullets="-")).strip()


def html_to_markdown_note(html: str) -> tuple[str, str]:
    """HTML → (Markdown 正文, 标题)。

    预处理：懒加载 img data-src 回填 src（公众号正文图全懒加载，不回填则提不到图）。
    正文双通道择优：trafilatura 去噪最强，但实测 2.2 对正文图启发式丢弃（markdown/html
    输出均不提图）；故与正文容器（#js_content/article）markdownify 版比较，图片引用多
    且长度达标者胜，否则取 trafilatura；标题优先 meta，再 #activity-name/h1/title。
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for img in soup.find_all("img"):
        if not (img.get("src") or "").startswith("http"):
            ds = img.get("data-src") or img.get("data-backsrc")
            if ds:
                img["src"] = ds
    cleaned = str(soup)

    tf_md: str | None = None
    title = ""
    try:
        import trafilatura
        tf_md = trafilatura.extract(cleaned, output_format="markdown", include_images=True,
                                    include_tables=True, include_links=True, include_comments=False)
        meta = trafilatura.extract_metadata(cleaned)
        if meta and meta.title:
            title = meta.title
    except Exception as e:  # noqa: BLE001 trafilatura 异常不致命，走兜底容器提取
        log.log_error("import", "trafilatura_failed", e, {})
    if not title:
        t = soup.select_one("#activity-name") or soup.find("h1") or soup.find("title")
        title = t.get_text(strip=True) if t else ""

    container = soup.select_one("#js_content") or soup.find("article") or soup.find("body")
    c_md = _markdownify_node(container) if container is not None else ""
    tf_md = (tf_md or "").strip()

    def _n_imgs(s: str) -> int:
        return len(re.findall(r"!\[[^\]]*\]\(https?://", s))

    if len(c_md) >= URL_MIN_TEXT_CHARS and _n_imgs(c_md) > _n_imgs(tf_md):
        md = c_md
    else:
        md = tf_md or c_md
    return md, (title or "").strip()


def _download_page_image(img_url: str, att_dir: Path, task_id: str, idx: int) -> str | None:
    """下载 MD 中单张远程图存附件；微信图床优先去尺寸后缀取原图，失败回落原 URL。"""
    cands = [img_url]
    ext = None
    m = _MMBIZ_RESIZE_RE.match(img_url)
    if m:
        ext = "." + (m.group(4) or "png").lower().replace("jpeg", "jpg")
        if ext not in _ALLOWED_IMG_EXT:
            ext = ".png"
        cands.insert(0, m.group(1) + (m.group(3) or ""))   # 原图优先，缩放版兜底
    for u in cands:
        try:
            if not is_safe_http_url(u, allow_http=True):
                continue
            resp = _safe_get(u, timeout=60, headers={"User-Agent": _UA, "Referer": "https://mp.weixin.qq.com/"})
            resp.raise_for_status()
            if not resp.content:
                continue
            if len(resp.content) > PAGE_IMG_MAX_BYTES:   # 评审 R-4：超大图跳过，保留远程 URL
                log.log("import", "page_image_too_large", "warn", {"url": u[:120], "bytes": len(resp.content)})
                continue
            if ext is None:
                ctype = (resp.headers.get("Content-Type") or "").lower().split(";")[0]
                ext = _IMG_CONTENT_TYPES.get(ctype) or Path(urlparse(u).path).suffix.lower()
            if ext not in _ALLOWED_IMG_EXT:
                ext = ".png"
            name = f"img_{task_id}_0_{idx}{ext}"
            att_dir.mkdir(parents=True, exist_ok=True)
            (att_dir / name).write_bytes(resp.content)
            return name
        except Exception as e:  # noqa: BLE001 单图失败不整单失败
            log.log_error("import", "page_image_download_failed", e, {"url": u[:120]})
    return None


def _localize_md_images(md: str, att_dir: Path, task_id: str) -> str:
    """MD 中远程图逐张本地化改写为 附件/ 引用；下载失败保留原 URL（与 PDF 单图策略一致）。"""
    n = 0

    def repl(m):
        nonlocal n
        alt, u = m.group(1), m.group(2)
        n += 1
        name = _download_page_image(u, att_dir, task_id, n)
        if not name:
            return m.group(0)
        return f"![{alt}]({ATTACH_DIR_NAME}/{name})"

    return re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", repl, md)


def _safe_note_name(title: str) -> str:
    """文章标题→笔记文件名：去非法字符、限长 60、空标题兜底（与上传文件名清洗同字符集）。"""
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]", "_", title or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:60] or "网页笔记"


def _url_worker(task_id: str, user_id: str, url: str, folder: Path) -> None:
    try:
        update_task(task_id, status="running")
        if not is_safe_http_url(url, allow_http=True):
            raise ValueError("链接不合法或指向内网地址，仅支持公网 http(s) 网页")
        try:
            html = _fetch_html(url)
        except requests.RequestException as e:
            raise ValueError(f"网页无法访问（{type(e).__name__}），请检查链接或稍后重试") from e
        if any(mk in html for mk in _URL_BLOCK_MARKS):
            raise ValueError("该页面需微信内验证，暂无法抓取；请在电脑浏览器打开该文章→另存为网页/PDF→用本地导入")
        md, title = html_to_markdown_note(html)
        if len(md) < URL_MIN_TEXT_CHARS:
            raise ValueError("未能提取到正文（可能是纯视频页或需登录），请改用本地导入")
        md = _localize_md_images(md, folder / ATTACH_DIR_NAME, task_id)
        # 正文加标题行：无 front-matter，与导入 PDF 产物同构（首行 # 标题）
        if title and not md.startswith("#"):
            md = f"# {title}\n\n{md}"
        name = uniquify_name(folder, _safe_note_name(title or urlparse(url).path.rstrip('/').split('/')[-1] or "网页笔记") + ".md")
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(md, encoding="utf-8")
        update_task(task_id, result_md=str(target))
        if sync_note_content(user_id, target, md):
            update_task(task_id, status="done", error="")
            log.log("import", "url_task_done", "success", {"task": task_id, "md": name, "chars": len(md)})
        else:
            update_task(task_id, status="failed", error="文件已落盘但正文入库失败，请删除后重新导入")
            log.log_error("import", "url_task_db_sync_failed", "upsert_note_content failed", {"task": task_id})
    except Exception as e:  # noqa: BLE001
        update_task(task_id, status="failed", error=str(e)[:300])
        log.log_error("import", "url_task_failed", e, {"task": task_id})


# ============================================================ 大 PDF 书籍分段（2026-10-04）
#
# 方案：docs/计划/2026-10-04-大PDF分段导入与阅读基础版方案.md
# 设计要点：段状态权威=文件系统（0 字节=待转，非空=已转）；整书文本层一个串行 worker；
# 扫描段前端逐段手动触发；页锚点合并保证重转只覆盖当次页；失败保留旧内容。

_LLPAGE_RE = re.compile(r"<!-- llpage:(\d+) -->")
_SEG_LOCKS: dict[str, threading.Lock] = {}
_SEG_LOCKS_GUARD = threading.Lock()


def _seg_lock(path: Path) -> threading.Lock:
    """按段文件绝对路径管理写锁（同段串行，防并发重转互覆）。"""
    key = str(Path(path).resolve())
    with _SEG_LOCKS_GUARD:
        lk = _SEG_LOCKS.get(key)
        if lk is None:
            lk = _SEG_LOCKS[key] = threading.Lock()
        return lk


def _paddle_convert(file_path: str, task_id: str) -> str:
    """提交 Paddle 作业→轮询→下载 jsonl，返回原始 jsonl 文本（调用方负责 _SEM）。

    2026-10-04 从 _pdf_worker 抽出，供整文件扫描转换与书籍段转换共用（架构收敛，不重复轮询逻辑）。
    轮询中同步回写 task 的 remote_job_id 与 progress_json（前端通用进度条依赖）。
    """
    job_id = paddle.submit_job(file_path)
    update_task(task_id, remote_job_id=job_id)
    deadline = time.time() + POLL_TIMEOUT_S
    transient_fails = 0
    jsonl_text = None
    while time.time() < deadline:
        try:
            data = paddle.query_job(job_id)
            state = data.get("state")
            if state == "done":
                json_url = (data.get("resultUrl") or {}).get("jsonUrl")
                if not json_url:
                    raise paddle.PaddleDocError("结果中没有 jsonUrl")
                jsonl_text = paddle.download_jsonl(json_url)
            elif state == "failed":
                raise paddle.PaddleDocError(f"解析任务失败: {data.get('errorMsg') or '未知原因'}")
        except paddle.PaddleDocTransientError as e:
            # 2026-10-01 用户误报根因：外网瞬时抖动（V2RAYN SSL 失败）不得一次判死整单
            transient_fails += 1
            log.log("import", "pdf_poll_transient", "warn",
                    {"task": task_id, "consecutive": transient_fails, "err": str(e)[:150]})
            if transient_fails >= POLL_TRANSIENT_MAX_FAILS:
                raise paddle.PaddleDocError(
                    f"网络连续 {transient_fails} 次不可用，任务终止，请检查网络后重新导入")
            time.sleep(POLL_INTERVAL_S)
            continue
        if jsonl_text is not None:
            break
        transient_fails = 0
        ep = data.get("extractProgress") or {}
        update_task(task_id, progress_json=json.dumps({
            "done": ep.get("extractedPages") or 0,
            "total": ep.get("totalPages") or 0,
        }))
        time.sleep(POLL_INTERVAL_S)
    if jsonl_text is None:
        raise paddle.PaddleDocError(f"转换超时（>{POLL_TIMEOUT_S // 60} 分钟），请稍后重试")
    return jsonl_text


def pdf_page_count(pdf_path) -> int:
    """pypdf 打开取总页数（xref 级，秒级，无需逐页读内容）。pdf_path 可为 Path 或 bytes。"""
    from pypdf import PdfReader
    src = io.BytesIO(pdf_path) if isinstance(pdf_path, (bytes, bytearray)) else str(pdf_path)
    r = PdfReader(src)
    try:
        return len(r.pages)
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def pdf_is_text_layer(pdf_path) -> bool:
    """文本层采样判定（审核 P1-7；2026-10-07 修复取样盲区）：全书等距至多 21 页 extract_text，≥ 4 页各自 ≥PDF_TEXT_MIN_CHARS 字符才判文本层。

    旧口径“前3/中3/后3”固定 9 点：正文只集中在书中某区间的书（如图文混排技术书）
    会整批采到水印页而误判扫描件（实测《机器学习实战》336 页仅中段 3 页命中→假阴性）。
    等距加密采样对任意分布都能命中，页数上限不变探测耗时。防“扫描书+版权页”误判
    仍由 ≥4 富页门槛保证；小样本（≤10 页）门槛收敛为样本数一半。pdf_path 可为 Path 或 bytes。
    """
    from pypdf import PdfReader
    src = io.BytesIO(pdf_path) if isinstance(pdf_path, (bytes, bytearray)) else str(pdf_path)
    try:
        r = PdfReader(src)
    except Exception as e:  # noqa: BLE001
        log.log_error("import", "pdf_sample_open_failed", e, {"pdf": getattr(pdf_path, "name", "<bytes>")})
        return False
    try:
        n = len(r.pages)
        k = min(n, 21)
        # 等距整除取点（升序去重）：覆盖全书任意正文分布
        cands = sorted({i * n // k for i in range(k)})
        rich = 0
        for i in cands:
            try:
                t = _clean_surrogates((r.pages[i].extract_text() or "").strip())
            except Exception:  # noqa: BLE001 单页探测失败当作非文本页
                t = ""
            if len(t) >= PDF_TEXT_MIN_CHARS:
                rich += 1
        return rich >= min(4, max(1, len(cands) // 2))
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def compute_pdf_segments(total_pages: int, seg_size: int | None = None) -> list[tuple[int, int]]:
    """按固定 seg_size 页切段，返回 [(from, to)] 1-based 闭区间（尾段不足保留真实页数）。"""
    if seg_size is None:
        from config import PDF_SEG_PAGE_SIZE
        seg_size = PDF_SEG_PAGE_SIZE
    segs: list[tuple[int, int]] = []
    s = 1
    while s <= total_pages:
        e = min(s + seg_size - 1, total_pages)
        segs.append((s, e))
        s = e + 1
    return segs


def segment_md_name(base: str, seg_from: int, seg_to: int) -> str:
    """段文件名：书·0001-0020.md（页码 4 位补零，字典序=页序）。"""
    return f"{base}\u00b7{seg_from:04d}-{seg_to:04d}.md"


def _split_anchors(text: str) -> dict[int, str]:
    """按 `<!-- llpage:N -->` 切为 {页码: 内容}；首锤子（标题行）与锤子前内容忽略。"""
    out: dict[int, str] = {}
    if not text:
        return out
    parts = _LLPAGE_RE.split(text)
    for i in range(1, len(parts), 2):
        try:
            num = int(parts[i])
        except ValueError:
            continue
        out[num] = parts[i + 1] if i + 1 < len(parts) else ""
    return out


def write_segment_md(seg_md_path: Path, title: str, anchored_md: str,
                     attempted: list[int] | None = None) -> tuple[int, str]:
    """页锚点合并（§4.4）：读现有→按 llpage 切字典→本次页覆盖→升序重组→.tmp+os.replace 原子写。

    attempted（本次尝试的页集合）：集合内但本次为空的页 → 显式覆盖为空节（审核 P2-9，重转可修脏页）。
    返回 (本次非空页数, 最终写入内容)；调用方拿内容去 sync_note_content。
    """
    newpages = _split_anchors(anchored_md)
    with _seg_lock(seg_md_path):
        existing = ""
        if seg_md_path.exists():
            try:
                existing = seg_md_path.read_text(encoding="utf-8")
            except OSError:
                existing = ""
        pages = _split_anchors(existing)
        if attempted is not None:
            for p in attempted:
                pages[p] = newpages.get(p, "")
        else:
            pages.update(newpages)
        body = "\n\n".join(f"<!-- llpage:{p} -->\n{pages[p].strip()}" for p in sorted(pages))
        out = (title.rstrip() + "\n\n" + body + "\n") if body else (title.rstrip() + "\n")
        seg_md_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = seg_md_path.with_suffix(seg_md_path.suffix + ".tmp")
        tmp.write_text(out, encoding="utf-8")
        os.replace(tmp, seg_md_path)
    return sum(1 for v in newpages.values() if v.strip()), out


def _ocr_convert_segment(pdf_path: Path, seg_from: int, seg_to: int, att_dir: Path, task_id: str) -> tuple[str, int]:
    """扫描段：pypdf 切段临时 PDF→_paddle_convert→_jsonl_to_markdown(带锚点)。返回 (anchored_md, 非空页数)。

    调用方负责 with _SEM；临时 PDF 落系统 temp，提交后删除。
    """
    from pypdf import PdfReader, PdfWriter
    r = PdfReader(str(pdf_path))
    tmp = ""
    try:
        w = PdfWriter()
        for i in range(seg_from - 1, min(seg_to, len(r.pages))):
            w.add_page(r.pages[i])
        fd, tmp = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        with open(tmp, "wb") as f:
            w.write(f)
        jsonl = _paddle_convert(tmp, task_id)
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
    md = _jsonl_to_markdown(jsonl, att_dir, task_id, page_from=seg_from, with_anchors=True)
    non_empty = sum(1 for v in _split_anchors(md).values() if v.strip())
    return md, non_empty


def _convert_one_segment(pdf_path: Path, att_dir: Path, seg_from: int, seg_to: int,
                         task_id: str, method: str, reader=None) -> tuple[str, int, int, str]:
    """转一个段（不自动回退，回退策略由调用方按覆盖率决定）。method in {"text","ocr"}。

    返回 (anchored_md, covered_pages, requested_pages, method)。reader 仅文本层路径传入（整书复用）。
    """
    requested = seg_to - seg_from + 1
    if method == "text":
        own = reader is None
        rr = reader
        try:
            if own:
                from pypdf import PdfReader
                rr = PdfReader(str(pdf_path))
            md, covered = extract_pdf_text_layer(
                pdf_path, att_dir, task_id, page_from=seg_from, page_to=seg_to, with_anchors=True, reader=rr)
        finally:
            if own and rr is not None:
                try:
                    rr.close()
                except Exception:  # noqa: BLE001
                    pass
        # 评审 I2：书籍文本层段同口径收口（与 _pdf_worker 一致）
        return _normalize_ocr_math_delims(md or ""), covered, requested, "text"
    with _SEM:
        md, covered = _ocr_convert_segment(pdf_path, seg_from, seg_to, att_dir, task_id)
    return md, covered, requested, "ocr"


def _group_page_ranges(nums: list[int]) -> list[tuple[int, int]]:
    """页码列表归并为升序连续闭区间：[1,2,3,7] → [(1,3),(7,7)]。"""
    out: list[tuple[int, int]] = []
    for n in sorted(nums):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


# 评审 C1（2026-11-17）：页充分性只数「有效文字」——内嵌图引用 (![..](..))、
# Markdown 结构符、空白、\ufffd 乱码字符不计。否则扫描全能王类整页位图页会靠
# 一条图引用+水印就凑过字数门槛，被判成文本层充分页而静默不补 OCR。
_PAGE_NOISE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|[#>*`|\-\s\ufffd]+")


def _page_valid_text_len(md: str) -> int:
    """页内容去掉图引用/结构符/空白/乱码后的有效文字字符数。"""
    return len(_PAGE_NOISE_RE.sub("", md or ""))


def pdf_hybrid_convert(pdf_path: Path, att_dir: Path, task_id: str) -> str:
    """PDF → Markdown 逐页零丢失转换（2026-11-17 用户裁定：不能遗漏任何一页的文字/图片）。

    取代旧「总字数/50% 覆盖率就换整份 OCR」口径：混合版式 PDF（扫描页+数字页）
    既不丢半页、也不整份重烧额度——有效文字充分的页保留原文（保真零成本），
    缺页/稀薄页（有效文字 <PDF_PAGE_TEXT_MIN，图引用与水印不计数）按连续区间
    补 OCR（长区间按 PDF_SEG_PAGE_SIZE 切桶，同书籍链路作业预算），按原页码合并；
    产物不带 llpage 注释（锚点仅内部合并用，不污染正文，评审 W3）。
    两条旧路径保留：总页数不可读→旧整文件语义；乱码率超门槛（CMap 残缺）→整份 OCR。
    OCR 提交失败/返回页数不足直接抛错——宁失败让用户重试，不静默丢页；
    补认空页不吞原文（评审 W1），真空白页留 warn 日志不判死。
    """
    try:
        total = pdf_page_count(pdf_path)
    except Exception as e:  # noqa: BLE001 页数不可读：降级旧口径
        log.log_error("import", "pdf_page_count_failed", e,
                      {"pdf": getattr(pdf_path, "name", "<bytes>")})
        total = 0
    if total <= 0:
        text, _ = extract_pdf_text_layer(pdf_path, att_dir, task_id)
        if text is not None and not _text_layer_garbled(text):
            return _normalize_ocr_math_delims(text)
        if text is not None:
            log.log("import", "pdf_text_layer_garbled_fallback", "warn",
                    {"task": task_id, "ufffd": text.count("\ufffd"), "chars": len(text)})
        with _SEM:
            jsonl = _paddle_convert(str(pdf_path), task_id)
        return _jsonl_to_markdown(jsonl, att_dir, task_id)
    md_all, _covered = extract_pdf_text_layer(pdf_path, att_dir, task_id,
                                              with_anchors=True)
    if _text_layer_garbled(md_all or ""):
        log.log("import", "pdf_text_layer_garbled_fallback", "warn",
                {"task": task_id, "ufffd": (md_all or "").count("\ufffd"),
                 "chars": len(md_all or "")})
        with _SEM:
            jsonl = _paddle_convert(str(pdf_path), task_id)
        return _jsonl_to_markdown(jsonl, att_dir, task_id)
    pages = _split_anchors(md_all or "")
    missing = [p for p in range(1, total + 1)
               if _page_valid_text_len(pages.get(p)) < PDF_PAGE_TEXT_MIN]
    if len(missing) == total:
        # 全部页无充分文本层（纯扫描/水印）：整份原件直接 OCR，同旧口径零回归
        with _SEM:
            jsonl = _paddle_convert(str(pdf_path), task_id)
        return _jsonl_to_markdown(jsonl, att_dir, task_id)
    from config import PDF_SEG_PAGE_SIZE
    for sf, st in _group_page_ranges(missing):
        s = sf
        while s <= st:
            # 长区间切桶（评审 m1）：单作业不超书籍链路同额，避免整体超时连坐
            e = min(s + PDF_SEG_PAGE_SIZE - 1, st)
            with _SEM:
                seg_md, _c = _ocr_convert_segment(pdf_path, s, e, att_dir, task_id)
            got = _split_anchors(seg_md)
            if len(got) < e - s + 1:
                # 云端丢页：拒收宁失败，不允许静默缺页（用户裁定铁律）
                raise paddle.PaddleDocError(
                    f"OCR 返回页数不足（{len(got)}/{e - s + 1}，第 {s}-{e} 页），请重试")
            for k, v in got.items():
                # 评审 W1：补认结果为空而原文有内容 → 保留原文，空结果不吞页
                if v.strip() or not (pages.get(k) or "").strip():
                    pages[k] = v
            blanks = [p for p in range(s, e + 1) if not (pages.get(p) or "").strip()]
            if blanks:
                # 真空白页合法（试卷末页留白）：留证不判死，区分于「云端丢页」硬错
                log.log("import", "pdf_hybrid_blank_pages", "warn",
                        {"task": task_id, "seg": f"{s}-{e}", "blank": len(blanks)})
            log.log("import", "pdf_hybrid_ocr_fill", "success",
                    {"task": task_id, "seg": f"{s}-{e}", "pages": total})
            s = e + 1
    log.log("import", "pdf_hybrid_done", "success",
            {"task": task_id, "pages": total, "ocr_pages": len(missing)})
    # 评审 W3：单文件产物不携 llpage 注释（书籍链路才靠锚点增量重写；此处一次性
    # 转换合并完成即弃，不让注释污染笔记源码视图与 LLM 上下文）
    body = "\n\n".join(pages[p].strip() for p in sorted(pages)
                       if (pages.get(p) or "").strip())
    return _normalize_ocr_math_delims(body)


def book_segment_status(book_dir: Path, base: str, total_pages: int,
                        seg_size: int | None = None) -> list[dict]:
    """逐段探测文件系统非空状态（权威），供 book 接口与 worker 聚合。"""
    segs = compute_pdf_segments(total_pages, seg_size)
    items = []
    for sf, st in segs:
        p = Path(book_dir) / segment_md_name(base, sf, st)
        items.append({"from": sf, "to": st, "name": p.name,
                      "converted": p.exists() and p.stat().st_size > 0})
    return items


def start_pdf_book_task(main_task_id: str, user_id: str, pdf_path: Path, book_dir: Path,
                        base: str, total_pages: int) -> None:
    """投递整书串行 worker（仅文本层大书）。daemon 线程，立即返回。"""
    t = threading.Thread(
        target=_pdf_book_worker, args=(main_task_id, user_id, pdf_path, book_dir, base, total_pages),
        daemon=True, name=f"import-pdf-book-{main_task_id}",
    )
    t.start()


def _pdf_book_worker(main_task_id: str, user_id: str, pdf_path: Path, book_dir: Path,
                     base: str, total_pages: int) -> None:
    """整书文本层串行逐段转换（审核 P1-4：单线程打开一次原件，避免 N 线程并发 PdfReader）。

    单段失败（含覆盖率不足）仅标记该段，不影响其余段（确认5=A：成功段永远保留）。
    """
    from config import PDF_SEG_PAGE_SIZE
    segs = compute_pdf_segments(total_pages, PDF_SEG_PAGE_SIZE)
    att_dir = Path(book_dir) / ATTACH_DIR_NAME
    update_task(main_task_id, status="running")
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(pdf_path))
    except Exception as e:  # noqa: BLE001 原件打不开→整书失败
        update_task(main_task_id, status="failed", error=f"打开原件失败：{str(e)[:200]}")
        return
    done_segs = 0
    failed_segs = 0
    try:
        for (sf, st) in segs:
            seg_md = Path(book_dir) / segment_md_name(base, sf, st)
            title = f"# {base} ({sf:04d}-{st:04d}页)"
            try:
                md, covered, requested, _m = _convert_one_segment(pdf_path, att_dir, sf, st, main_task_id, "text", reader=reader)
                if requested <= 0 or covered / requested < 0.5:
                    raise RuntimeError(f"文本层覆盖率不足（{covered}/{requested}），可强制 OCR 重转")
                _cnt, out = write_segment_md(seg_md, title, md, attempted=list(range(sf, st + 1)))
                if not sync_note_content(user_id, seg_md, out):
                    raise RuntimeError("正文入库失败")
                done_segs += 1
            except Exception as e:  # noqa: BLE001 单段失败不致命
                failed_segs += 1
                log.log_error("import", "pdf_book_seg_failed", e, {"main": main_task_id, "seg": f"{sf}-{st}"})
            update_task(main_task_id, progress_json=json.dumps({
                "done": done_segs, "failed": failed_segs, "total": len(segs), "is_text_layer": True, "pages": total_pages}))
        final_err = "" if failed_segs == 0 else f"{failed_segs} 个段失败，可重转"
        update_task(main_task_id, status="done", error=final_err, progress_json=json.dumps({
            "done": done_segs, "failed": failed_segs, "total": len(segs), "is_text_layer": True, "pages": total_pages}))
        log.log("import", "pdf_book_worker_done", "success", {"main": main_task_id, "done": done_segs, "failed": failed_segs})
    finally:
        try:
            reader.close()
        except Exception:  # noqa: BLE001
            pass


def start_segment_convert(task_id: str, user_id: str, main_task_id: str, pdf_path: Path,
                          book_dir: Path, base: str, seg_from: int, seg_to: int, method: str) -> None:
    """手动转单个段（扫描书逐段 / 失败段重转 / force_ocr）。daemon 线程。"""
    t = threading.Thread(
        target=_segment_convert_worker, args=(task_id, user_id, main_task_id, pdf_path, book_dir, base,
                                              seg_from, seg_to, method),
        daemon=True, name=f"import-seg-convert-{task_id}",
    )
    t.start()


def _segment_convert_worker(task_id: str, user_id: str, main_task_id: str, pdf_path: Path,
                            book_dir: Path, base: str, seg_from: int, seg_to: int, method: str) -> None:
    """单段转换 worker：转→覆盖率门槛→页锚点合并写盘→入库；失败保留旧文件内容（审核 P2-F）。"""
    att_dir = Path(book_dir) / ATTACH_DIR_NAME
    seg_md = Path(book_dir) / segment_md_name(base, seg_from, seg_to)
    title = f"# {base} ({seg_from:04d}-{seg_to:04d}页)"
    update_task(task_id, status="running")
    try:
        md, covered, requested, _m = _convert_one_segment(pdf_path, att_dir, seg_from, seg_to, task_id, method)
        if requested <= 0 or covered / requested < 0.5:
            raise RuntimeError(f"覆盖率不足（{covered}/{requested}），未达 50% 门槛")
        _cnt, out = write_segment_md(seg_md, title, md, attempted=list(range(seg_from, seg_to + 1)))
        if not sync_note_content(user_id, seg_md, out):
            raise RuntimeError("正文入库失败")
        update_task(task_id, status="done", error="")
        log.log("import", "segment_convert_done", "success",
                {"task": task_id, "main": main_task_id, "seg": f"{seg_from}-{seg_to}", "covered": covered})
    except Exception as e:  # noqa: BLE001
        update_task(task_id, status="failed", error=str(e)[:300])
        log.log_error("import", "segment_convert_failed", e,
                      {"task": task_id, "main": main_task_id, "seg": f"{seg_from}-{seg_to}"})


# ============================================================ MD 删除与附件同存同删（2026-10-06）
#
# 规则（用户裁定）：图片与 MD 同存同删。同一附件目录可能被多个 MD 共享
# （书籍分段 MD / 同目录多笔记），故按引用计数删除：仅清理被删 MD 引用且
# 无其他存留笔记再引用的图片；原件 PDF/非图片附件永不回收（评审 P1-2）；
# 附件目录全空才移除；删整个文件夹走 rmtree 不受影响。
#
# 引用识别以磁盘真实文件名为准做包含判定（评审 P0：正则截断形态会少算存留
# 引用导致误删），兼容原始/局部编码/全编码三种形态与 Windows 大小写不敏感（P1-1）。
# 前提：全系统附件引用 writer 均落在上述三形态内（import/图片导入均已核）；
# 若接入混排编码的新 writer 需同步扩展 _att_ref_search_forms（方向只会多保留不会误删）。

NOTE_SCAN_EXTS = {".md", ".markdown", ".txt"}   # 与 routes_bridge._MD_EXT 对齐的笔记扩展集
_ATT_REF_PREFIXES = (f"{ATTACH_DIR_NAME}/", f"{quote(ATTACH_DIR_NAME)}/")


def _att_ref_search_forms(name: str) -> set[str]:
    """磁盘文件名的全部可能引用形态（前缀原始/编码 × 名字原始/局部编码/全编码），比较时由调用方 casefold。"""
    partial = re.sub(r"""[ \t\r\n()<>\[\]"'|]""", lambda m: quote(m.group(0)), name)
    return {pre + nv
            for pre in _ATT_REF_PREFIXES
            for nv in (name, partial, quote(name))}


def _att_disk_forms(att_dir: Path) -> dict[str, list[str]]:
    """一次性预计算磁盘文件名→casefold 引用形态表（评审二轮 P2-新1：免逐存留笔记重复列目录）。"""
    try:
        entries = [p for p in att_dir.iterdir() if p.is_file()]
    except OSError:
        return {}
    return {f.name: [s.casefold() for s in _att_ref_search_forms(f.name)] for f in entries}


def _names_referenced(content: str, disk_forms: dict[str, list[str]]) -> set[str]:
    """返回 disk_forms（磁盘文件形态表）中被 content 引用到的那些（包含判定，只会多保留不会误删）。"""
    low = (content or "").casefold()
    return {name for name, forms in disk_forms.items() if any(s in low for s in forms)}


def delete_md_with_attachment_cleanup(md_path: Path) -> tuple[bool, list[str]]:
    """删除笔记文件并回收其独占附件图片（同存同删）。返回 (笔记是否已删除, 被删附件名)。"""
    md_path = Path(md_path)
    try:
        content = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    att_dir = md_path.parent / ATTACH_DIR_NAME
    # 围栏（评审 P2-4）：附件目录自身被做成指向外部 symlink 时不碰
    att_ok = att_dir.is_dir() and att_dir.resolve(strict=False).is_relative_to(md_path.parent.resolve(strict=False))
    disk_forms = _att_disk_forms(att_dir) if att_ok else {}
    candidates = {n for n in _names_referenced(content, disk_forms)
                  if Path(n).suffix.lower() in _ALLOWED_IMG_EXT}
    try:
        md_path.unlink()
        ok = True
    except FileNotFoundError:
        ok = True                      # 已被并发删除：目标达成
    except OSError:
        ok = False
    removed: list[str] = []
    if ok and candidates:
        # 存留扫描用 os.walk 显式捕 onerror（评审二轮 P1-新：rglob 会静默吞权限错误少算 keep → 反向误删）
        keep: set[str] = set()
        scan_failed = False

        def _on_walk_error(_e: OSError) -> None:
            nonlocal scan_failed
            scan_failed = True

        for dirpath, _dirs, fnames in os.walk(att_dir.parent, onerror=_on_walk_error):
            if scan_failed or candidates <= keep:
                break
            for fn in sorted(fnames):
                p = Path(dirpath) / fn
                if p.suffix.lower() not in NOTE_SCAN_EXTS or not p.is_file():
                    continue
                try:
                    keep |= _names_referenced(p.read_text(encoding="utf-8", errors="replace"), disk_forms)
                except OSError:
                    scan_failed = True     # 评审 P1-3：读不动保守放弃
                    break
        if scan_failed:
            keep |= candidates             # 宁可泄漏不可误删
        for name in sorted(candidates - keep):
            fp = att_dir / name
            if not fp.is_file():
                continue
            try:
                fp.unlink()
                removed.append(name)
            except OSError:
                pass
        try:
            if att_dir.is_dir() and not any(att_dir.iterdir()):
                att_dir.rmdir()
        except OSError:
            pass
    return ok, removed
