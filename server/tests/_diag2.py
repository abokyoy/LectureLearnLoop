# -*- coding: utf-8 -*-
"""诊断2（临时）：1-20 页逐页行数对齐情况 + 目录页原始行形态 + 页眉 y 分布。"""
import glob
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
out = io.StringIO()

from pypdf import PdfReader  # noqa: E402
from services.import_service import _extract_layer_blocks, _build_font_lines  # noqa: E402

pdf = glob.glob(r"E:\LLM\LectureLearnLoop\server\data\vault\5b22ff93dcc5\**\*.pdf", recursive=True)[0]
r = PdfReader(pdf)
blocks, _ = _extract_layer_blocks(r, None, "", 0, 20, with_font_meta=True)
align = {}
for pno, txt, frags, ph in blocks:
    fl = _build_font_lines(frags)
    lines = txt.split("\n")
    ok = len(lines) == len(fl)
    align[pno + 1] = ok
    print(f"page {pno+1}: aligned={ok} txt={len(lines)} fl={len(fl)} ph={ph}", file=out)
    if ok and pno + 1 in (7, 18, 19):
        ys = [f[4] for f in fl if f[0].strip() and f[4]]
        print(f"  y range: {min(ys):.1f}~{max(ys):.1f}; top rows:", file=out)
        for t_, fs_, dom_, x_, y_ in fl[:4]:
            print(f"    y={y_} fs={fs_:.1f} dom={dom_[-14:] if dom_ else ''!r} t={t_[:30]!r}", file=out)
    if not ok and pno + 1 in (18, 19):
        # 打印失配位置附近对照
        for i in range(min(len(lines), len(fl))):
            if lines[i].strip() != fl[i][0].strip():
                print(f"  first diff at [{i}] txt={lines[i][:50]!r} fl={fl[i][0][:50]!r}", file=out)
                break
print("aligned pages:", sorted(k for k, v in align.items() if v), file=out)
print("MISaligned pages:", sorted(k for k, v in align.items() if not v), file=out)
Path(__file__).with_name("_diag2_result.txt").write_text(out.getvalue(), encoding="utf-8")
print("done")
