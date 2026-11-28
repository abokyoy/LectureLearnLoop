# -*- coding: utf-8 -*-
"""PDF 文本层乱码率门槛 → 整份自动回落 Paddle OCR（2026-11-02 三段，用户裁定方案A+自动触发）。

背景：文本层优先策略下，CMap 残缺的数学 PDF「命中文本层但产物大量 \ufffd」，旧逻辑不会再走
OCR。真机实测：《测试.pdf》文本层产物 3477 字符含 57 个 \ufffd（1.87%），同文件 Paddle OCR
产物零乱码、40 个 LaTeX 分数（含文本层配对不中的 1/2）。对照《大书.pdf》69917 字符 0 乱码。

规则（_text_layer_garbled，双口径防误杀）：\ufffd 绝对数 ≥ 20 且 占非空白字符比 ≥ 0.5%
才判不可用；worker 命中门槛 → 弃文本层产物，整份回落 Paddle（既有路径）。

运行（server/ 目录）：python -m pytest tests/test_pdf_ocr_gate_s3.py -v
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import import_service as imp  # noqa: E402


# ---------------------------------------------------------------- 纯函数：判定

def test_clean_text_not_garbled():
    assert imp._text_layer_garbled("") is False
    assert imp._text_layer_garbled("普通笔记，没有乱码。" * 50) is False


def test_real_case_triggers():
    # 《测试.pdf》实测：3477 字符、57 个 \ufffd → 必须判不可用
    body = "北京" * 1700 + "\ufffd" * 57
    assert imp._text_layer_garbled(body) is True


def test_few_scattered_not_triggered():
    # 大文档零星乱码（70000 字符仅 10 个）：占比过低，不误杀
    body = "x" * 69990 + "\ufffd" * 10
    assert imp._text_layer_garbled(body) is False


def test_many_but_low_ratio_not_triggered():
    # 绝对数达标但占比 <0.5%：仍属可用范围（双口径缺一不可）
    body = "y" * 40000 + "\ufffd" * 25
    assert imp._text_layer_garbled(body) is False


def test_threshold_boundary():
    # 恰好 20 个且占比过线 → 触发；19 个 → 不触发
    body20 = "z" * 500 + "\ufffd" * 20
    body19 = "z" * 500 + "\ufffd" * 19
    assert imp._text_layer_garbled(body20) is True
    assert imp._text_layer_garbled(body19) is False


# ---------------------------------------------------------------- worker 接入

def _fake_jsonl(text: str) -> str:
    return json.dumps({"result": {"layoutParsingResults": [
        {"markdown": {"text": text, "images": {}}}]}}) + "\n"


def _run_worker(tmp_path, monkeypatch, layer_ret, jsonl_text, total):
    """跑 _pdf_worker，返回 (落盘 md 文本, paddle 提交次数)。

    total 必须给真实页数：评审 W2——不 patch pdf_page_count 时假 PDF 会退到
    total<=0 降级分支，worker 主链路（hybrid 逐页合并）就没人看守了。"""
    import services.paddle_doc_client as paddle
    calls = {"submit": 0}

    def fake_submit(path):
        calls["submit"] += 1
        return "fake-job-g"

    monkeypatch.setattr(paddle, "submit_job", fake_submit)
    monkeypatch.setattr(paddle, "query_job",
                        lambda jid: {"state": "done",
                                     "resultUrl": {"jsonUrl": "http://x.invalid/r.jsonl"}})
    monkeypatch.setattr(paddle, "download_jsonl", lambda url: jsonl_text)
    monkeypatch.setattr(imp, "POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(imp, "extract_pdf_text_layer", lambda *a, **kw: layer_ret)
    monkeypatch.setattr(imp, "pdf_page_count", lambda p: total)
    monkeypatch.setattr(imp, "update_task", lambda tid, **kw: None)
    monkeypatch.setattr(imp, "sync_note_content", lambda uid, p, c: True)

    pdf = tmp_path / "附件" / "测试.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4 fake")
    target = tmp_path / "测试.md"
    imp._pdf_worker("t1", "u1", pdf, target)
    return (target.read_text(encoding="utf-8") if target.exists() else None), calls["submit"]


def test_garbled_layer_falls_back_to_ocr(tmp_path, monkeypatch):
    garbled = "\ufffd" * 30 + "正文" * 100          # ≥20 且占比高 → 门槛触发
    _, submits = _run_worker(tmp_path, monkeypatch, (garbled, 4),
                             _fake_jsonl("则 $\\frac{a}{x}=\\frac{x}{a-x}$，即可求解"), 4)
    target = tmp_path / "测试.md"
    md = target.read_text(encoding="utf-8")
    assert submits == 1, "乱码文本层未回落 Paddle"
    assert "\\frac{a}{x}" in md and "\ufffd" not in md


def test_clean_layer_still_skips_ocr(tmp_path, monkeypatch):
    clean = "内嵌文本层充足的普通讲义，零乱码，不该耗远端额度。" * 10
    # 主链路语义：带页锚且有效文字达标 → 逐页判定全命中，零 OCR
    _, submits = _run_worker(tmp_path, monkeypatch,
                             (_anchored([1], lambda p: clean), 1), _fake_jsonl("不该被用到"), 1)
    assert submits == 0, "正常文本层被误回落 OCR（回退不零 diff）"
    md = (tmp_path / "测试.md").read_text(encoding="utf-8")
    assert md == clean
    assert "llpage" not in md, "单文件产物不得泄漏页锚注释（评审 W3）"


# ---------------------------------------------------------------- 逐页零丢失（2026-11-17 用户裁定）
#
# 实弹背景：混合版式试卷（扫描试题页+数字答案页）旧口径「50% 覆盖率不足→整份
# 回落 OCR」被用户否定：任何一页的文字/图片都不许丢。新策略 pdf_hybrid_convert：
# 文本层充分页保留原文，缺失/稀薄页按连续区间补 OCR，按原页序合并；页数不足必败。

def _anchored(pages, body=lambda p: (f"第{p}页正文内容，足够长能通过逐页稀薄门槛的判定。" * 2)):
    return "\n\n".join(f"<!-- llpage:{p} -->\n{body(p)}" for p in pages)


def test_group_page_ranges():
    assert imp._group_page_ranges([1, 2, 3, 7, 9, 8]) == [(1, 3), (7, 9)]
    assert imp._group_page_ranges([]) == []
    assert imp._group_page_ranges([5]) == [(5, 5)]


def _hybrid_stubs(monkeypatch, total, layer_md):
    """搭好 hybrid 依赖桩，返回 (seg_calls 记录列表, paddle_full 记录列表)。"""
    calls = {"seg": [], "full": []}
    monkeypatch.setattr(imp, "pdf_page_count", lambda p: total)
    monkeypatch.setattr(imp, "extract_pdf_text_layer",
                        lambda *a, **kw: (layer_md, layer_md.count("llpage:")))

    def fake_seg(pdf_path, sf, st, att, tid):
        calls["seg"].append((sf, st))
        return (_anchored(range(sf, st + 1),
                          lambda p: f"第{p}页试题OCR补认内容，长度同样过门槛校验。" * 2),
                st - sf + 1)

    def fake_full(path, tid):
        calls["full"].append((path, tid))
        return '{"result": {"layoutParsingResults": [{"markdown": {"text": "整份OCR", "images": {}}}]}}'

    monkeypatch.setattr(imp, "_ocr_convert_segment", fake_seg)
    monkeypatch.setattr(imp, "_paddle_convert", fake_full)
    monkeypatch.setattr(imp, "_jsonl_to_markdown",
                        lambda j, a, t, **kw: "整份OCR后的完整正文内容。" * 30)
    return calls


def test_hybrid_fills_missing_pages_in_order(tmp_path, monkeypatch):
    """实弹同款 15 页混合版式：第 1-10 页扫描无文本层、第 11-15 页答案有文本层
    → 只对缺页区间补一次 OCR，合并后页序与内容俱完整，两半都不丢。"""
    layer = _anchored(range(11, 16), lambda p: f"第{p}页答案原文，文本层充分。" * 3)
    calls = _hybrid_stubs(monkeypatch, 15, layer)
    md = imp.pdf_hybrid_convert(tmp_path / "试.pdf", tmp_path / "附件", "t9")
    assert calls["seg"] == [(1, 10)], f"只对缺页连续区间补认一次: {calls['seg']}"
    assert not calls["full"], "局部缺页不得整份重烧 OCR"
    # 页序：试题页(1-10)在前、答案页(11-15)在后，且两层内容俱在
    pos_exam = md.find("第1页试题OCR补认内容")
    pos_last_exam = md.find("第10页试题OCR补认内容")
    pos_ans = md.find("第11页答案原文")
    assert 0 <= pos_exam < pos_last_exam < pos_ans, (pos_exam, pos_last_exam, pos_ans)
    assert "llpage" not in md, "单文件产物不泄漏页锚注释（评审 W3）"


def test_hybrid_imgref_watermark_page_still_ocrd(tmp_path, monkeypatch):
    """评审 C1：扫描全能王页=整页位图图引用+水印文本层，图引用字符不得计入
    有效文字——否则该页骗过字数门槛静默不补 OCR，用户裁定场景直接失效。"""
    img_page = ("<!-- llpage:1 -->\n![图片](附件/img_t1_0_1.png)\n\n"
                "<!-- llpage:2 -->\n" + "第二页数字正文，内容有效文字足够长过门槛。" * 2)
    calls = _hybrid_stubs(monkeypatch, 2, img_page)
    md = imp.pdf_hybrid_convert(tmp_path / "扫.pdf", tmp_path / "附件", "t11")
    assert calls["seg"] == [(1, 1)], f"图引用+水印凑长不算充分: {calls['seg']}"
    assert "第1页试题OCR补认内容" in md
    assert "![图片](附件/img_t1_0_1.png)" not in md, "补认结果应覆盖占位图引用页"


def test_hybrid_thin_watermark_page_also_ocrd(tmp_path, monkeypatch):
    """扫描页只带水印/页脚薄文本（<PDF_PAGE_TEXT_MIN）也算缺页：不能被噪声字
    符糊过去当成已覆盖（旧盲区：局部文本层骗过总字数门槛的同族变体）。"""
    thin = ("<!-- llpage:1 -->\n第一页正文足够长，数字页保留原文不参与 OCR 补认，这一句就过门槛。\n\n"
            "<!-- llpage:2 -->\n扫描全能王创建\n\n"
            + _anchored([3, 4, 5]))
    calls = _hybrid_stubs(monkeypatch, 5, thin)
    md = imp.pdf_hybrid_convert(tmp_path / "水.pdf", tmp_path / "附件", "t8")
    assert calls["seg"] == [(2, 2)], f"稀薄水印页必须单独补认: {calls['seg']}"
    assert "扫描全能王" not in md and "第2页试题OCR补认内容" in md


def test_hybrid_full_coverage_zero_ocr(tmp_path, monkeypatch):
    """全部页文本层充分 → 零 OCR 调用（正常数字 PDF 不白烧额度）。"""
    calls = _hybrid_stubs(monkeypatch, 3, _anchored([1, 2, 3]))
    md = imp.pdf_hybrid_convert(tmp_path / "数.pdf", tmp_path / "附件", "t7")
    assert not calls["seg"] and not calls["full"]
    assert "第3页正文内容" in md


def test_hybrid_pure_scan_falls_back_whole(tmp_path, monkeypatch):
    """无任何充分文本层页（纯扫描）→ 整份原件直接 OCR，同旧口径不切临时件。"""
    calls = _hybrid_stubs(monkeypatch, 4, "")
    md = imp.pdf_hybrid_convert(tmp_path / "扫.pdf", tmp_path / "附件", "t6")
    assert calls["full"] and calls["full"][0][0].endswith("扫.pdf")
    assert not calls["seg"]
    assert md.startswith("整份OCR后的完整正文内容")


def test_hybrid_ocr_page_shortage_raises(tmp_path, monkeypatch):
    """云端丢页必败：补认返回页数少于请求页数 → 抛错拒绝静默缺页（用户裁定铁律）。"""
    calls = _hybrid_stubs(monkeypatch, 15, _anchored(range(11, 16),
                                                     lambda p: f"第{p}页答案原文，充分。" * 4))

    def short_seg(pdf_path, sf, st, att, tid):
        calls["seg"].append((sf, st))
        return _anchored(range(sf, st)), 0   # 少返一页

    monkeypatch.setattr(imp, "_ocr_convert_segment", short_seg)
    import pytest
    with pytest.raises(imp.paddle.PaddleDocError):
        imp.pdf_hybrid_convert(tmp_path / "缺.pdf", tmp_path / "附件", "t5")


def test_hybrid_empty_ocr_result_keeps_original(tmp_path, monkeypatch):
    """评审 W1：补认锚点齐全但某页内容为空 → 不得用空串吞掉该页原有内容，
    产物页数仍齐（宁留水印原文也不静默减页）。"""
    layer = _anchored([2, 3], lambda p: f"第{p}页数字正文，有效文字足够长过门槛校验。" * 2)
    thin1 = "<!-- llpage:1 -->\n本页扫描页只有水印。"
    calls = _hybrid_stubs(monkeypatch, 3, thin1 + "\n\n" + layer)

    def empty_seg(pdf_path, sf, st, att, tid):
        calls["seg"].append((sf, st))
        return "<!-- llpage:1 -->\n", 1      # 锚点在、内容为空

    monkeypatch.setattr(imp, "_ocr_convert_segment", empty_seg)
    md = imp.pdf_hybrid_convert(tmp_path / "空.pdf", tmp_path / "附件", "t12")
    assert calls["seg"] == [(1, 1)]
    assert "本页扫描页只有水印。" in md, "空补认结果不得吞掉原文"


def test_hybrid_long_gap_split_into_buckets(tmp_path, monkeypatch):
    """评审 m1：45 页连续缺页按 PDF_SEG_PAGE_SIZE 切桶多次提交，
    单作业规模与书籍链路同预算，不死在一棵超时树上。"""
    from config import PDF_SEG_PAGE_SIZE
    n = PDF_SEG_PAGE_SIZE * 2 + 5          # 45（桶宽 20 时）
    tail = _anchored([n + 1], lambda p: f"第{p}页末页数字正文，有效文字充分。" * 2)
    calls = _hybrid_stubs(monkeypatch, n + 1, tail)
    imp.pdf_hybrid_convert(tmp_path / "长.pdf", tmp_path / "附件", "t13")
    expect = [(1, PDF_SEG_PAGE_SIZE), (PDF_SEG_PAGE_SIZE + 1, PDF_SEG_PAGE_SIZE * 2),
              (PDF_SEG_PAGE_SIZE * 2 + 1, n)]
    assert calls["seg"] == expect, calls["seg"]


def test_hybrid_unreadable_pages_keeps_legacy(tmp_path, monkeypatch):
    """总页数不可读（加密/损坏）→ 降级旧整文件口径：文本层达标即用，不阻断。"""
    monkeypatch.setattr(imp, "pdf_page_count", lambda p: 0)
    clean = "页数探测失败时的旧语义保留：文本层命中即用不强烧 OCR。" * 10
    monkeypatch.setattr(imp, "extract_pdf_text_layer", lambda *a, **kw: (clean, 0))
    monkeypatch.setattr(imp, "_paddle_convert",
                        lambda path, tid: (_ for _ in ()).throw(AssertionError("不该 OCR")))
    md = imp.pdf_hybrid_convert(tmp_path / "坏.pdf", tmp_path / "附件", "t4")
    assert md == clean

