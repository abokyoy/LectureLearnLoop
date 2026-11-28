# -*- coding: utf-8 -*-
"""课堂课件导出：把已归档的板书页（PNG + 老师针对该图的口播讲稿）拼成 PDF / PPTX。

依赖纪律（用户裁定：零渲染链、不引 playwright/cairosvg）：
- PDF 走已装的 fpdf2 + Pillow；PPTX 走 python-pptx（传递依赖 lxml/Pillow 均已存在）。
- 图片本身是浏览器端 ECharts/rough 合成后上传的成品 PNG，服务端不做任何矢量光栅化。
- 中文：fpdf2 需要 TTF 字体文件，按有序候选挑（env XZ_CJK_FONT → 系统 simhei）；
  实在找不到字体就降级为「纯图无文字」，绝不让乱码进课件（PPTX 用文本框，无此问题）。
"""
from __future__ import annotations

import os
from pathlib import Path

from logger_module import debug_logger as log
from services import board_lesson as BL

_PDF_MARGIN = 10.0        # mm
_PDF_TEXT_H = 52.0        # mm：底部讲稿区高度
_PPT_W_IN = 13.333        # 16:9
_PPT_H_IN = 7.5
_TEXT_MAX = 1200


def _cjk_font() -> str | None:
    """有序候选挑一个可用的中文 TTF；全落空返回 None（调用方降级为纯图）。"""
    cands = [os.getenv("XZ_CJK_FONT") or "",
             r"C:\Windows\Fonts\simhei.ttf",
             r"C:\Windows\Fonts\simfang.ttf",
             str(Path(__file__).resolve().parent.parent / "static" / "fonts" / "cjk.ttf")]
    for c in cands:
        if c and Path(c).is_file():
            return c
    return None


def _slides_with_image(slides: list[dict]) -> list[dict]:
    """可导出的页：有图、文件在、尺寸在单页闸内。

    体积这一条是导出侧自己的防御：旧版本或人为塞进课件目录的超大 PNG
    不该把整份 PDF/PPTX 拖到内存里拼（fpdf2/Pillow 都是直读原文件）。"""
    out = []
    for s in (slides or []):
        if not (s.get("has_image") and s.get("image_path")):
            continue
        try:
            sz = os.path.getsize(s["image_path"])
        except OSError:
            continue
        if sz <= 0 or sz > BL._IMG_MAX:
            log.log_error("xz_board", "export_skip_oversize", f"{s['image_path']}={sz}")
            continue
        out.append(s)
    return out


def _fit(img_w: int, img_h: int, box_w: float, box_h: float) -> tuple[float, float]:
    r = min(box_w / float(img_w), box_h / float(img_h))
    return max(1.0, img_w * r), max(1.0, img_h * r)


def build_pdf(slides: list[dict], out_path: str, title: str = "") -> dict:
    """一页一张板书图 + 底部讲稿。返回 {pages, with_text}。"""
    from fpdf import FPDF
    from PIL import Image

    items = _slides_with_image(slides)
    if not items:
        return {"success": False, "error": "本课还没有可导出的课件页"}
    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(False)
    pdf.set_margins(_PDF_MARGIN, _PDF_MARGIN, _PDF_MARGIN)
    font = _cjk_font()
    with_text = bool(font)
    if with_text:
        pdf.add_font("cjk", style="", fname=font)
    page_w = pdf.w - 2 * _PDF_MARGIN
    pic_h = pdf.h - 2 * _PDF_MARGIN - (_PDF_TEXT_H if with_text else 0)
    for s in items:
        pdf.add_page()
        try:
            with Image.open(s["image_path"]) as im:
                iw, ih = im.size
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "export_pdf_img_failed", f"{s['image_path']}: {e}")
            continue
        w, h = _fit(iw, ih, page_w, pic_h)
        pdf.image(s["image_path"], x=(pdf.w - w) / 2, y=_PDF_MARGIN, w=w, h=h)
        if not with_text:
            continue
        y = _PDF_MARGIN + h + 4
        cap = (s.get("caption") or "").strip()[:_TEXT_MAX]
        head = (s.get("title") or "").strip()[:80]
        pdf.set_font("cjk", size=11)
        if head:
            pdf.set_xy(_PDF_MARGIN, min(y, pdf.h - _PDF_TEXT_H + 2))
            pdf.multi_cell(page_w, 5.2, head)
            y = pdf.get_y() + 1.5
        if cap:
            pdf.set_font("cjk", size=9.5)
            pdf.set_xy(_PDF_MARGIN, min(y, pdf.h - _PDF_TEXT_H + 8))
            pdf.multi_cell(page_w, 4.6, cap)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(out))
    return {"success": True, "pages": len(items), "with_text": with_text}


def build_pptx(slides: list[dict], out_path: str, title: str = "") -> dict:
    """一页一张图铺满画布，讲稿进底部文本框（PowerPoint 自带中文字体渲染，无字体候选问题）。"""
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from PIL import Image

    items = _slides_with_image(slides)
    if not items:
        return {"success": False, "error": "本课还没有可导出的课件页"}
    prs = Presentation()
    prs.slide_width = Inches(_PPT_W_IN)
    prs.slide_height = Inches(_PPT_H_IN)
    blank = prs.slide_layouts[6]
    cap_h = 1.35
    for s in items:
        slide = prs.slides.add_slide(blank)
        try:
            with Image.open(s["image_path"]) as im:
                iw, ih = im.size
        except Exception as e:  # noqa: BLE001
            log.log_error("xz_board", "export_pptx_img_failed", f"{s['image_path']}: {e}")
            continue
        w, h = _fit(iw, ih, _PPT_W_IN, _PPT_H_IN - cap_h)
        slide.shapes.add_picture(s["image_path"], Inches((_PPT_W_IN - w) / 2),
                                 Inches(0.15), Inches(w), Inches(h))
        cap = (s.get("caption") or "").strip()[:_TEXT_MAX]
        head = (s.get("title") or "").strip()[:80]
        tb = slide.shapes.add_textbox(Inches(0.35), Inches(_PPT_H_IN - cap_h),
                                      Inches(_PPT_W_IN - 0.7), Inches(cap_h - 0.15))
        tf = tb.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        if head:
            r = p.add_run()
            r.text = head
            r.font.size = Pt(16)
            r.font.bold = True
        if cap:
            p2 = tf.add_paragraph()
            r2 = p2.add_run()
            r2.text = cap
            r2.font.size = Pt(12)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))
    return {"success": True, "pages": len(items), "with_text": True}


def export(uid: str, lesson_key: str, fmt: str = "pdf", title: str = "") -> dict:
    """导出本课课件到 vault 课件目录，回可下载引用 {rel, name, pages, fmt}。"""
    fmt = (fmt or "pdf").strip().lower()
    if fmt not in ("pdf", "pptx"):
        return {"success": False, "error": "只支持 fmt=pdf 或 fmt=pptx"}
    course = BL.get_course(uid, lesson_key)
    if not course:
        return {"success": False, "error": "本课还没有课件页"}
    slides = BL.list_slides(uid, lesson_key)
    if not _slides_with_image(slides):
        return {"success": False, "error": "本课还没有已归档的课件图"}
    t = (title or course.get("title") or "课堂课件").strip()
    name = BL._CTRL_RE.sub("_", t)[:40] or "课堂课件"
    rel = f"课件/{lesson_key}/课件_{name}.{fmt}"
    d = BL._lesson_dir(uid, lesson_key)
    if d is None:
        return {"success": False, "error": "课件键非法"}
    out_path = str(d / Path(rel).name)
    r = (build_pdf if fmt == "pdf" else build_pptx)(slides, out_path, title=t)
    if not r.get("success"):
        return r
    BL.set_export_rel(uid, lesson_key, rel)
    log.log("xz_board", "lesson_export", "success",
            {"uid": uid, "lesson_key": lesson_key, "fmt": fmt, "pages": r["pages"],
             "with_text": r.get("with_text")})
    return {"success": True, "rel": rel, "name": Path(rel).name, "fmt": fmt,
            "pages": r["pages"], "with_text": r.get("with_text")}
