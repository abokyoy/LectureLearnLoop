# -*- coding: utf-8 -*-
"""资料库服务（2026-11-17 资料库×目标驱动学习增强，M1）。

设计权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md §5.5
职责：materials 表 CRUD + 上传去重 + 后台转换 worker（复用 import_service PDF 管线：
文本层优先 → 乱码/无文本层回落 PaddleDoc OCR → 公式定界收口）。

口径约定（同 import_service 评审 MF-3）：
- worker 线程不触碰 Flask g / 请求上下文，user_id 显式传参；
- DB 连接 get_kms().db_manager.get_connection()，with 上下文提交；
- 转换并发复用 import_service._SEM（全局信号量限 2，禁止另起一套打爆 Paddle 队列）；
- 失败置 failed + error 真实原因（报错文案规范），重试=同一行重跑，不新建记录。

临时附件（R2 裁定）：source='conv_temp' 的行由课程生成链裁决——
生成成功 promote() 转正，失败 discard() 删行删文件。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path

import config
from logger_module import debug_logger as log

KINDS = ("pdf", "md", "txt")
SOURCES = ("upload", "conv_temp")   # 暂存附件由生成链裁决（R2：promote/discard）
MAX_CHARS = 2_000_000        # 单份硬上限（§8：超限拒收"资料过大，请拆分后上传"）
MAX_UPLOAD_BYTES = 100 * 1024 * 1024   # 原始文件字节上限 100MB（防线：拒绝巨型上传）
TOC_ITEM_MAX = 80            # 清单条目文字上限（提取返回超长即拒）
TOC_EXCERPT_MAX = 2500       # 单条目原文摘录上限（字符，路线 C 课文生成挂接用）
ANSWER_BLOCK_MAX = 8000      # 独立答案区截断上限（字符，R13/2026-11-17 exam 配对方案）


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


def _user_dir(user_id: str) -> Path:
    p = config.DATA_DIR / "materials" / str(user_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_COLS = ("id, title, kind, status, char_count, source, error, created_time")


def _to_dict(row) -> dict:
    return dict(zip(("id", "title", "kind", "status", "char_count", "source", "error",
                     "created_time"), row))


def list_materials(user_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute(
            f"SELECT {_COLS} FROM materials WHERE user_id = ? ORDER BY id DESC",
            (str(user_id),)).fetchall()
    return [_to_dict(r) for r in rows]


def get_material(mid: int, user_id: str, with_text: bool = False) -> dict | None:
    """按 (id, user_id) 双条件取行——强制用户隔离（横向越权防线，同 import_service）。"""
    extra = ", text_md, toc_json" if with_text else ""
    with _db() as conn:
        row = conn.execute(
            f"SELECT id, title, kind, status, char_count, source, error, file_path{extra} "
            f"FROM materials WHERE id = ? AND user_id = ?",
            (mid, str(user_id))).fetchone()
    if not row:
        return None
    keys = ["id", "title", "kind", "status", "char_count", "source", "error", "file_path"]
    if with_text:
        keys += ["text_md", "toc_json"]
    return dict(zip(keys, row))


def reference_count(mid: int, user_id: str) -> int:
    """该资料被多少学习目标引用（goal_materials × 本人 goals，删除提示用 §7.1）。"""
    with _db() as conn:
        return conn.execute(
            "SELECT COUNT(1) FROM goal_materials gm JOIN learning_goals g ON gm.goal_id = g.id "
            "WHERE gm.material_id = ? AND g.user_id = ?", (mid, str(user_id))).fetchone()[0]


def save_upload(user_id: str, filename: str, data: bytes,
                source: str = "upload") -> tuple[dict, bool]:
    """落盘 + 建 pending 行 + 启动转换。返回 (material 行, 是否已存在去重命中)。

    去重：content_hash 命中本人已有资料 → 不新建不重转（课件归档内容级去重同款语义）。
    source='conv_temp'：对话临时附件（M2 生成链成功后 promote 转正，失败 discard）。
    去重命中时不改已有行 source（已有正式资料不因附件路径而被动过）。
    """
    if source not in SOURCES:
        raise ValueError("source 只支持 upload/conv_temp")
    name = Path(filename or "material").name.strip() or "material"
    ext = Path(name).suffix.lower().lstrip(".")
    if ext not in KINDS:
        raise ValueError(f"不支持的文件类型 .{ext}（只接受 pdf/md/txt）")
    if not data:
        raise ValueError("文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("文件超过 100MB 上限，请拆分后上传")
    h = _hash(data)
    with _db() as conn:
        hit = conn.execute(
            f"SELECT id FROM materials WHERE user_id = ? AND content_hash = ?",
            (str(user_id), h)).fetchone()
    if hit:
        m = get_material(hit[0], user_id)
        if m:
            return m, True
    from services import import_service
    d = _user_dir(user_id)
    stored = d / import_service.uniquify_name(d, name)
    stored.write_bytes(data)
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO materials (user_id, title, kind, file_path, content_hash, status, source) "
            "VALUES (?,?,?,?,?,'pending',?)",
            (str(user_id), stored.stem, ext, str(stored), h, source))
        mid = cur.lastrowid
    m = get_material(mid, user_id)
    start_convert(mid, str(user_id), stored, ext)
    return m, False


def retry(mid: int, user_id: str) -> dict | None:
    """failed → pending 重跑同一行（文件还在，原地重试，不新建记录）。"""
    m = get_material(mid, user_id)
    if not m:
        return None
    if m["status"] != "failed":
        raise ValueError("仅失败资料可重试")
    p = Path(m["file_path"])
    if not p.exists():
        raise ValueError("原始文件已丢失，请重新上传")
    with _db() as conn:
        conn.execute("UPDATE materials SET status='pending', error='' WHERE id=? AND user_id=?",
                     (mid, str(user_id)))
    start_convert(mid, str(user_id), p, m["kind"])
    return get_material(mid, user_id)


def update_title(mid: int, user_id: str, title: str) -> bool:
    title = str(title or "").strip()
    if not title or len(title) > 80:
        raise ValueError("资料显示名需 1~80 字")
    with _db() as conn:
        cur = conn.execute("UPDATE materials SET title = ? WHERE id = ? AND user_id = ?",
                           (title, mid, str(user_id)))
        return cur.rowcount > 0


def delete(mid: int, user_id: str) -> bool:
    """删行 + 删文件；转换中的行拒绝删除（防 worker 写完孤儿数据，状态机幂等纪律）。

    goal_materials 关联行**保留**（悬置）：课程树徽章需继续显示「资料已删除」占位（§8），
    关联行随目标删除时由 routes_courses.delete_goal 统一清理。"""
    m = get_material(mid, user_id)
    if not m:
        return False
    if m["status"] == "pending":
        raise ValueError("资料转换中，完成或删除后再试")
    with _db() as conn:
        conn.execute("DELETE FROM materials WHERE id = ? AND user_id = ?", (mid, str(user_id)))
    try:
        p = Path(m["file_path"])
        if p.exists():
            p.unlink()
    except OSError:
        pass
    return True


def promote(mid: int, user_id: str) -> None:
    """对话临时附件转正（R2：课程生成成功即转正，永久保留）。"""
    with _db() as conn:
        conn.execute("UPDATE materials SET source='upload' WHERE id = ? AND user_id = ?",
                     (mid, str(user_id)))


def discard(mid: int, user_id: str) -> None:
    """对话临时附件丢弃（R2：课程生成失败不留垃圾）。仅限 conv_temp 行，防误删正式资料。"""
    m = get_material(mid, user_id)
    if m and m["source"] == "conv_temp":
        delete(mid, user_id)


# ---------------------------------------------------------------- 目录清单（M3 路线 C，R5 懒提取）

_TOC_PROMPT = """你是资料目录提取专家。请通读下面这份资料（第 {i}/{n} 片），提取其**全量**目录/考点条目清单：
资料里每一个主题、概念、公式、题目、问答都必须成为一条，一条不许遗漏，不许合并概括。
每条输出：
- item：考点条目名（不超过 30 字，用资料自己的说法）；
- anchor：该条目对应原文段落的开头连续子串（4~20 字，逐字摘自原文，用于定位）。
只返回一个 JSON 对象，不要任何其他文字：
{{"items": [{{"item": "条目名", "anchor": "原文开头片段"}}]}}

资料内容（{title}）：
-----
{text}
-----"""


def parse_toc(raw) -> list | None:
    """toc_json 字符串 → 条目列表（合法才返回），异常返 None（读侧降级不炸）。"""
    if not raw:
        return None
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(items, dict):
        items = items.get("items")
    if isinstance(items, list) and items and all(
            isinstance(x, dict) and str(x.get("item") or "").strip() for x in items):
        return items
    return None


def ensure_toc(m: dict, user_id: str, beat=None) -> list:
    """懒提取全量目录清单并缓存复用（R5：仅超预算配对时首次触发，积分记该次生成）。

    beat: 可选心跳回调，每个分片 LLM 返回后按 beat(已完成片数, 总片数) 调用一次
    （长任务续期任务注册表 TTL + 2026-11-18 用户裁定让进度条能按片爬坡）。

    m 需含 id/title/text_md/toc_json（调用方 get_material(with_text=True) 取好）。
    返回 [{"item","anchor","off"}]（off=条目所在分片在全文中的起始偏移，定位锚）。
    提取失败抛 RuntimeError（§8：不落脏数据、清单不缓存，下次自动重试）。
    LLM 出口缝复用 course_service._llm（计费/降级链收敛，测试 monkeypatch cs._llm 即可）。"""
    cached = parse_toc(m.get("toc_json"))
    if cached:
        return cached
    text = m.get("text_md") or ""
    if not text.strip():
        raise RuntimeError(f"资料「{m['title']}」无正文，无法建立目录")
    from services import course_service as cs
    chunk = max(int(config.TOC_CHUNK_CHARS), 1000)
    pieces = [text[i:i + chunk] for i in range(0, len(text), chunk)]
    items: list = []
    for pi, piece in enumerate(pieces):
        raw = cs._llm(_TOC_PROMPT.format(i=pi + 1, n=len(pieces), title=m["title"],
                                         text=piece),
                      scene="资料目录提取", uid=user_id)
        if beat:
            beat(pi + 1, len(pieces))
        try:
            data = cs.extract_json(raw)
        except ValueError as e:
            raise RuntimeError(f"资料「{m['title']}」目录提取失败（输出非法 JSON）") from e
        got = data.get("items") if isinstance(data, dict) else None
        if not isinstance(got, list) or not got:
            raise RuntimeError(f"资料「{m['title']}」目录提取结果为空")
        for it in got:
            name = str((it or {}).get("item") or "").strip() if isinstance(it, dict) else ""
            if not name or len(name) > TOC_ITEM_MAX:
                raise RuntimeError(f"资料「{m['title']}」目录条目非法: {name!r}")
            items.append({"item": name,
                          "anchor": str((it.get("anchor") or "").strip())[:40],
                          "off": pi * chunk})
    with _db() as conn:
        conn.execute("UPDATE materials SET toc_json = ? WHERE id = ? AND user_id = ?",
                     (json.dumps(items, ensure_ascii=False), m["id"], str(user_id)))
    log.log("material", "toc_built", "success", {"mid": m["id"], "items": len(items),
                                                 "chunks": len(pieces)})
    return items


def _locate(text: str, it: dict, floor: int) -> int:
    """条目定位：anchor 逐字→条目前 6 字→分片起点兼底；单调不回头（防重叠乱序）。"""
    for a in ((it.get("anchor") or "").strip(), (it.get("item") or "").strip()[:6]):
        if a:
            p = text.find(a, min(floor, len(text)))
            if p >= 0:
                return p
            p = text.find(a)
            if p >= 0:
                return p
    return min(int(it.get("off") or 0), len(text))


def excerpt_for_ref(m: dict, n: int) -> str:
    """按 (资料行 m, 条目号 1-based) 取原文摘录段（路线 C 课文/题包挂资料用）。

    区间=本条目定位点到下一条目定位点（无下一锚点则取 TOC_EXCERPT_MAX 长）；
    资料已删/清单缺失返空串（§8：降级不阻断，课文照常基于概要生成）。"""
    items = parse_toc(m.get("toc_json"))
    text = m.get("text_md") or ""
    if not items or not (1 <= n <= len(items)) or not text:
        return ""
    starts = []
    floor = 0
    for it in items:
        p = max(_locate(text, it, floor), floor)
        starts.append(p)
        floor = p
    start = starts[n - 1]
    end = starts[n] if n < len(starts) and starts[n] > start else min(start + TOC_EXCERPT_MAX, len(text))
    return text[start:end][:TOC_EXCERPT_MAX]


# ------------------------------------------------- 题目型判定与答案区识别（exam 强制配对路线）
# 设计权威源：docs/superpowers/specs/2026-11-17-exam-material-forced-pairing-design.md §3.1
# R11 纯代码判定（不花 LLM 积分，宁可错判成 C 不可漏判试卷）；R13 识别不到就当无答案。
# 全部规则已在事故真实材料 242 上正则回放验证（_tmp_review/_rv_answer_replay_result.txt）。

_EXAM_TITLE_RE = re.compile(r"试卷|试题|考试|测验|exam|midterm|final", re.I)
_EXAM_SCORE_RE = re.compile(r"[（(]\s*\d+\s*分\s*[）)]")          # 分值标注 (N分)
_EXAM_ANSWER_STYLE_RE = re.compile(r"\d+\s*[.．]\s*答案")          # "N.答案" 样式
_ANSWER_HEAD_RE = re.compile(
    r"参\s*考\s*答\s*案|答\s*案\s*及\s*评\s*分|答\s*案\s*与\s*评\s*分|"
    r"试\s*题\s*答\s*案|试\s*卷\s*答\s*案")                        # 区标题级特征（允许 OCR 碎裂空白）
_EXAM_SCAN_HEAD = 40000      # 正文判定只扫前 4 万字（控开销，短路求值）


def is_exam_material(title: str, text: str) -> bool:
    """题目型资料判定（R11，纯代码，命中任一即 True）：
    ① 标题含试卷/试题/考试/测验/exam/midterm/final；
    ② 正文分值标注密度 ≥8 处；
    ③ 正文 "N.答案" 样式 ≥5 处（真卷 OCR 掉括号时②失效的兜底；
      事故材料实测①标题不含"试卷"未命中、靠②=39 处兜住，②③不可省）。"""
    if _EXAM_TITLE_RE.search(title or ""):
        return True
    head = (text or "")[:_EXAM_SCAN_HEAD]
    if len(_EXAM_SCORE_RE.findall(head)) >= 8:
        return True
    return len(_EXAM_ANSWER_STYLE_RE.findall(head)) >= 5


def find_answer_block(text: str) -> str:
    """独立答案区识别（R13；Blocker-1 修正版：真卷答案页眉逐页重复，
    "取最后一次命中"会只剩最后一页几百字——已实测证伪并废弃）。规则：
    - 取 **≥50% 位置上的首次命中** 为起点（挡卷首说明文字
      "试题答案一律填涂在答题纸上"类误命中——事故材料 hit@2.9% 即此）；
    - 护栏：起点后 400 字内必须出现 "N.答案"/"答案示例" 样式，否则返空串（安全侧）；
    - 截取 text[pos : pos+ANSWER_BLOCK_MAX]；无命中返空串（当无答案）。
    真卷 242 回放：pos=11042（81.4%）、2523 字、含第 1~25 题答案+作文评分标准。"""
    text = text or ""
    n = len(text)
    if not n:
        return ""
    hits = [m.start() for m in _ANSWER_HEAD_RE.finditer(text)]
    after = [h for h in hits if h >= n * 0.5]
    if not after:
        return ""
    pos = after[0]
    if not re.search(r"\d+\s*[.．]\s*答案|答案示例", text[pos:pos + 400]):
        return ""
    return text[pos:pos + ANSWER_BLOCK_MAX]


# ---------------------------------------------------------------- 转换 worker

def start_convert(mid: int, user_id: str, path: Path, kind: str) -> None:
    t = threading.Thread(target=_convert_worker, args=(mid, user_id, path, kind),
                         daemon=True, name=f"material-convert-{mid}")
    t.start()


def _convert_one(mid: int, user_id: str, path: Path, kind: str) -> str:
    """单份资料转文字（同步纯函数，测试可直接调，不经线程）。"""
    from services import import_service as imp
    if kind == "pdf":
        att_dir = path.parent / imp.ATTACH_DIR_NAME
        # 逐页零丢失（2026-11-17 用户裁定，混合版式试卷实弹：扫描试题页+数字答案页
        # 旧口径静默丢页）：文本层页保留原文，扫描/水印页逐页补 OCR 按页序合并，
        # 与文件导入 _pdf_worker 同一公共函数（架构收敛）
        text = imp.pdf_hybrid_convert(path, att_dir, f"material{mid}")
    else:
        text = imp.decode_text_bytes(path.read_bytes())
    text = imp._clean_surrogates(text or "")
    if not text.strip():
        raise ValueError("资料无有效文字内容（可能为空白文档）")
    if len(text) > MAX_CHARS:
        raise ValueError(f"资料超过 {MAX_CHARS // 10000} 万字上限，请拆分后上传")
    return imp._normalize_ocr_math_delims(text)


def _convert_worker(mid: int, user_id: str, path: Path, kind: str) -> None:
    try:
        text = _convert_one(mid, user_id, path, kind)
        with _db() as conn:
            conn.execute(
                "UPDATE materials SET text_md = ?, char_count = ?, status = 'ready', error = '' "
                "WHERE id = ? AND user_id = ?",
                (text, len(text), mid, str(user_id)))
        log.log("material", "convert_done", "success", {"mid": mid, "chars": len(text)})
    except Exception as e:  # noqa: BLE001 失败置 failed 留真实原因，绝不吞
        msg = str(e)[:300] or type(e).__name__
        with _db() as conn:
            conn.execute("UPDATE materials SET status = 'failed', error = ? "
                         "WHERE id = ? AND user_id = ?", (msg, mid, str(user_id)))
        log.log_error("material", "convert_failed", msg, {"mid": mid, "user": user_id})


def recover_on_startup(conn_factory) -> None:
    """服务重启遗留 pending 置 failed（import_service.recover_tasks_on_startup 同语义：
    线程瞬态不可恢复，用户点重试即可，不留假 pending）。"""
    try:
        conn = conn_factory()
        try:
            cur = conn.execute(
                "UPDATE materials SET status='failed', error='服务重启导致转换中断，请重试' "
                "WHERE status='pending'")
            if cur.rowcount:
                log.log("material", "recover_pending_failed", "warn", {"rows": cur.rowcount})
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 恢复失败不阻塞启动（同 import_service 口径）
        log.log_error("material", "recover_failed", str(e))
