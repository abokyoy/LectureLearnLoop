# -*- coding: utf-8 -*-
"""诊断（临时）：对比 pypdf extract_text 行数与 _build_font_lines 行数，找出 tidy 回退原因。"""
import glob
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
out = io.StringIO()

from pypdf import PdfReader  # noqa: E402
from services.import_service import _extract_layer_blocks  # noqa: E402

pdf = glob.glob(r"E:\LLM\LectureLearnLoop\server\data\vault\5b22ff93dcc5\**\*.pdf", recursive=True)[0]
r = PdfReader(pdf)
blocks, _ = _extract_layer_blocks(r, None, "", 4, 8, with_font_meta=True)
for pno, txt, frags, ph in blocks:
    from services.import_service import _build_font_lines
    fl = _build_font_lines(frags)
    lines = txt.split("\n")
    print(f"page {pno+1}: txt_lines={len(lines)} font_lines={len(fl)} frags={len(frags)} ph={ph}", file=out)
    if len(lines) != len(fl):
        for i in range(min(len(lines), len(fl))):
            mark = "  " if lines[i].strip() == fl[i][0].strip() else "XX"
            if mark == "XX":
                print(f"  {mark} [{i}] txt={lines[i]!r:40s} fl={fl[i][0]!r}", file=out)
        print(f"  tail txt={lines[len(fl):][:5]!r} tail fl={[x[0] for x in fl[len(lines):]][:5]!r}", file=out)
Path(__file__).with_name("_diag_lines_result.txt").write_text(out.getvalue(), encoding="utf-8")
print("done")
