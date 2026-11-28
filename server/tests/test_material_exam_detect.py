# -*- coding: utf-8 -*-
"""题目型判定与答案区识别纯函数断言（exam 强制配对路线 R11/R13，材料域）。

设计权威源：docs/superpowers/specs/2026-11-17-exam-material-forced-pairing-design.md §3.1/§4.1
覆盖：is_exam_material 三条规则与边界（7 vs 8 密度、③" N.答案" 4 vs 5）、
事故材料形态复刻（标题不含"试卷"靠分值密度兜底）/
find_answer_block：多页答案页眉取 ≥50% 首命中而非最后（锁死评审 Blocker-1）、
卷首说明文字不误启、护栏不过返空、inline 无区返空、OCR 空白碎裂、截断上限。
运行方式（server/ 目录）：python -m pytest tests/test_material_exam_detect.py -v
纯函数测试，不触库、不调 LLM、不烧积分。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import material_service as ms  # noqa: E402


# ================================================================ is_exam_material（R11）

class TestIsExam:
    def test_title_keyword(self):
        assert ms.is_exam_material("2026初三期中语文试卷", "任意正文")
        assert ms.is_exam_material("七年级 UNIT1 TEST 测验", "")
        assert ms.is_exam_material("FINAL EXAM 复习讲义", "")

    def test_title_not_hit_body_density_fallback(self):
        """事故材料形态复刻：标题「2026北京海淀初三（上）期中语文」不含关键词，
        正文分值标注 8 处起兜底判真（实测回放①未命中、②=39 处命中）。"""
        body = "1.下列加点字读音正确的一项是（2 分）" * 8
        assert not ms._EXAM_TITLE_RE.search("2026北京海淀初三（上）期中语文")
        assert ms.is_exam_material("2026北京海淀初三（上）期中语文", body)

    def test_density_boundary_7_vs_8(self):
        body8 = "（2 分）" * 8
        body7 = "（2 分）" * 7
        assert ms.is_exam_material("普通标题", body8)
        assert not ms.is_exam_material("普通标题", body7)

    def test_answer_style_rule3_boundary(self):
        """③ "N.答案" 样式：真卷 OCR 掉括号时②失效，5 处起兜底、4 处不算。"""
        body5 = "".join(f"{i}.答案：B\n" for i in range(1, 6))
        body4 = "".join(f"{i}.答案：B\n" for i in range(1, 5))
        assert ms.is_exam_material("整理稿", body5)
        assert not ms.is_exam_material("整理稿", body4)

    def test_plain_lecture_negative(self):
        text = "牛顿第二定律：F=ma。（3分）的例题只出现两个（5 分）（6分）。"
        assert not ms.is_exam_material("高一物理力学讲义", text)

    def test_scan_head_only_40k(self):
        """判定只扫前 4 万字：超限长文尾部的分值标注不参与（控开销）。"""
        tail = "（2 分）" * 100
        body = "x" * ms._EXAM_SCAN_HEAD + tail
        assert not ms.is_exam_material("长讲义", body)


# ================================================================ find_answer_block（R13）

def _exam_doc(pre_intro: str, pages: list, pre_body: int) -> str:
    """构造多页眉真卷形态：卷首说明 + 大段题目正文 + 尾部逐页重复的答案区页眉。"""
    ans_pages = "".join(
        f"试卷答案及评分参考 第{k}页（共 {len(pages)} 页）" +
        "".join(f"{q}.答案：B（2 分）" for q in qs)
        for k, qs in enumerate(pages, 1))
    return pre_intro + "题" * pre_body + ans_pages


class TestFindAnswerBlock:
    def test_multipage_header_first_hit_not_last(self):
        """Blocker-1 锁死：答案页眉逐页重复时必须取 ≥50% 首次命中（第1页起），
        旧"取最后命中"规则同卷只剩最后一页——第 1~2 页答案全丢。"""
        text = _exam_doc("试题答案一律填涂或书写在答题纸上。", [[1, 2], [3, 4], [5, 6]], 600)
        block = ms.find_answer_block(text)
        assert block.startswith("试卷答案及评分参考 第1页")   # 首命中而非第3页
        for q in (1, 2, 3, 4, 5, 6):
            assert f"{q}.答案：B" in block                    # 全部题号都在区内

    def test_front_matter_not_started(self):
        """卷首说明文字（hit<50%）不误启：全文只有前半部命中 → 当无答案返空。"""
        text = "请注意：试题答案一律填涂在答题纸上，考试结束收回试卷。" + "纯题目正文" * 500
        assert ms.find_answer_block(text) == ""

    def test_guardrail_fail_returns_empty(self):
        """护栏：起点后 400 字内无 "N.答案"/"答案示例" 样式 → 返空（安全侧）。"""
        text = "题" * 1000 + "参考答案" + "说明性文字，没有任何题号样式。" * 60
        assert ms.find_answer_block(text) == ""

    def test_inline_answers_no_block(self):
        """答案 inline 跟在每题后面的资料（无独立答案区特征）→ 返空，不重复挂。"""
        text = "1.选择题（2 分）答案：B\n2.选择题（2 分）答案：C\n" * 40
        assert ms.find_answer_block(text) == ""

    def test_ocr_whitespace_tolerant(self):
        """OCR 碎裂空白：「参 考 答 案」标题与「1 . 答案」样式都要能识别。"""
        text = "题" * 800 + "参 考 答 案\n" + "1 . 答案：B（2 分）" * 5
        block = ms.find_answer_block(text)
        assert block.startswith("参 考 答 案") and "1 . 答案：B" in block

    def test_truncate_at_cap(self):
        """超长答案区截断至 ANSWER_BLOCK_MAX（前段正文须足够长使标题过 50% 阈）。"""
        text = "题" * 10000 + "参考答案\n1.答案：B\n" + "答" * 8000
        assert len(ms.find_answer_block(text)) == ms.ANSWER_BLOCK_MAX

    def test_empty_text(self):
        assert ms.find_answer_block("") == ""
