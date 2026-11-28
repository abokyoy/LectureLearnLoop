# -*- coding: utf-8 -*-
"""board_plot_ops 转换器单测（表现统一轮，2026-11-24 用户裁定）。

锁两件事：
1. 可转图型产出的每个动作必须能过 LLM 剧本同款结构闸（board_ops.
   _validate_op_data + id/d 串正则）——转换器写错笔画契约=白板渲染器坏图，
   这层闸是唯一防线；
2. 不可转图型必须安静返回 None（退回 TBCharts 静态），绝不抛错炸 board_draw。
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import board_ops as BO            # noqa: E402
from services import board_plot as BP           # noqa: E402
from services import board_plot_ops as BPO      # noqa: E402


def _plot(spec):
    ok, res = BP.validate_plot(spec)
    assert ok, res
    return res


class _Struct(unittest.TestCase):
    """公共结构断言：每个转换产物都要过一遍。"""

    def _check(self, play, min_ops=2):
        self.assertIsInstance(play, dict)
        self.assertEqual(len(play["steps"]), 2)          # [动画主体, 空终帧]
        self.assertEqual(play["title"], "")
        ops = play["ops"]
        self.assertGreaterEqual(len(ops), min_ops)
        self.assertLessEqual(len(ops), 70)
        seen = set()
        for i, o in enumerate(ops):
            oid, op, d = o["id"], o["op"], o["data"]
            self.assertTrue(BO._ID_RE.match(oid), f"id 非法 {oid}")
            self.assertNotIn(oid, seen, "id 必须全局唯一")
            seen.add(oid)
            self.assertEqual(o["step"], 0, "逐笔图全部动作归 step0")
            self.assertIn(op, ("line", "path", "ellipse", "text", "math"))
            BO._validate_op_data(op, d, i)               # LLM 同款闸，过不了=bug
            for k, hi in (("x", BO.W), ("y", BO.H), ("x1", BO.W), ("y1", BO.H),
                          ("x2", BO.W), ("y2", BO.H), ("cx", BO.W),
                          ("cy", BO.H)):
                if k in d:
                    self.assertGreaterEqual(d[k], -0.05, f"{oid}.{k} 出画 {d[k]}")
                    self.assertLessEqual(d[k], hi + 0.05, f"{oid}.{k} 出画 {d[k]}")
            if op == "path":
                self.assertTrue(BO._D_RE.match(d["d"]), f"{oid} d 串含非法记号")
                self.assertLess(len(d["d"]), BO.MAX_D_LEN)
            if op == "ellipse":
                self.assertLessEqual(d["cx"] + d["rx"], BO.W + 1)
                self.assertLessEqual(d["cy"] + d["ry"], BO.H + 1)
            if op == "text":
                self.assertTrue(d["t"].strip())


class FunctionTypeTest(_Struct):
    def test_basic_curve_axes_marks(self):
        res = _plot({"plot_type": "function", "curves": [{"expr": "x^2"}],
                     "x_range": [-3, 3],
                     "marks": [{"name": "顶点", "curve": 0, "x": 0}],
                     "guides": [{"mark": "顶点", "to": "y", "label": "对称轴"}],
                     "tangents": [{"curve": 0, "x": 2, "label": "切线"}],
                     "shades": [{"x_from": 0, "x_to": 2}]})
        play = BPO.spec_to_ops(res)
        self._check(play, min_ops=10)
        kinds = [o["op"] for o in play["ops"]]
        self.assertIn("path", kinds)                     # 曲线本体
        self.assertIn("line", kinds)                     # 轴/辅助线/切线
        self.assertIn("text", kinds)                     # 刻度与标记名
        texts = " ".join(o["data"].get("t", "") for o in play["ops"]
                         if o["op"] == "text")
        self.assertIn("顶点", texts)                     # 命名标记必须落字
        self.assertIn("切线", texts)

    def test_sampled_curve_d_len_capped(self):
        # 601 采样点必须抽稀：d 串不得逼近 3000 字符闸
        res = _plot({"plot_type": "function", "curves": [{"expr": "sin(x)"}],
                     "x_range": [-6.2, 6.2]})
        play = BPO.spec_to_ops(res)
        self._check(play)
        for o in play["ops"]:
            if o["op"] == "path":
                self.assertLess(len(o["data"]["d"]), 2200)


class NumberlineTimelineTest(_Struct):
    def test_numberline(self):
        res = _plot({"plot_type": "numberline", "range": [-5, 5],
                     "points": [{"v": 2, "label": "A"}],
                     "intervals": [{"from": -1, "to": 3, "label": "解集"}]})
        self._check(BPO.spec_to_ops(res))

    def test_timeline(self):
        res = _plot({"plot_type": "timeline", "events": [
            {"t": 1912, "label": "民国", "note": "肇始"},
            {"t": 1949, "label": "建国"},
            {"t": 1978, "label": "改革开放", "note": "转折"}]})
        play = BPO.spec_to_ops(res)
        self._check(play)
        texts = " ".join(o["data"].get("t", "") for o in play["ops"]
                         if o["op"] == "text")
        for lab in ("民国", "建国", "改革开放", "转折"):
            self.assertIn(lab, texts)                    # 事件名与注记一个不丢


class GeometryTest(_Struct):
    def test_points_segments_circle_dims(self):
        res = _plot({"plot_type": "geometry",
                     "points": [{"x": 0, "y": 0, "label": "A"},
                                {"x": 4, "y": 0, "label": "B"},
                                {"x": 2, "y": 3, "label": "C"}],
                     "segments": [{"a": "A", "b": "B"}, {"a": "B", "b": "C"}],
                     "circles": [{"cx": 2, "cy": 1, "r": 0.8}],
                     "dims": [{"a": "A", "b": "B", "label": "底=4"}],
                     "notes": [{"x": 2, "y": 1.5, "text": "高"}]})
        play = BPO.spec_to_ops(res)
        self._check(play, min_ops=8)
        texts = " ".join(o["data"].get("t", "") for o in play["ops"]
                         if o["op"] == "text")
        for lab in ("A", "B", "C", "底=4", "高"):
            self.assertIn(lab, texts)                    # 点名/尺寸/注记全落字

    def test_angles_ticks_fall_back(self):
        # 弧记号第一轮不转：宁可退回 ECharts 全量静态，不可缺画误导
        res = _plot({"plot_type": "geometry",
                     "points": [{"x": 0, "y": 0, "label": "A"},
                                {"x": 3, "y": 0, "label": "B"},
                                {"x": 0, "y": 4, "label": "C"}],
                     "segments": [{"a": "A", "b": "B"}, {"a": "B", "b": "C"}],
                     "angles": [{"at": "A", "from": "B", "to": "C"}]})
        self.assertIsNone(BPO.spec_to_ops(res))


class FlowTest(_Struct):
    def test_shapes_and_edge_arrows(self):
        res = _plot({"plot_type": "diagram", "shape": "flow",
                     "nodes": [{"id": "a", "text": "审题"},
                               {"id": "b", "text": "建模", "shape": "diamond"},
                               {"id": "c", "text": "作答", "shape": "ellipse"}],
                     "edges": [{"from": "a", "to": "c"},
                               {"from": "b", "to": "a", "label": "重来"},
                               {"from": "a", "to": "b", "label": "对"}]})
        play = BPO.spec_to_ops(res)
        self._check(play, min_ops=10)
        lines = [o for o in play["ops"] if o["op"] == "line"]
        self.assertTrue(any(o["data"].get("arrow") == 2 for o in lines),
                        "连线末段必须带箭头（流程图的方向感就在箭头上）")
        texts = " ".join(o["data"].get("t", "") for o in play["ops"]
                         if o["op"] == "text")
        for w in ("审题", "建模", "作答", "重来", "对"):
            self.assertIn(w, texts)


class NotConvertibleTest(_Struct):
    def _none(self, spec):
        self.assertIsNone(BPO.spec_to_ops(_plot(spec)))

    def test_stats_polar_unitcircle_tree_mermaid(self):
        self._none({"plot_type": "stats", "shape": "bar",
                    "categories": ["a", "b"],
                    "series": [{"name": "x", "values": [1, 2]}]})
        self._none({"plot_type": "stats", "shape": "pie",
                    "slices": [{"label": "优", "value": 30},
                               {"label": "良", "value": 70}]})
        self._none({"plot_type": "polar", "curves": [{"expr": "1+cos(x)"}]})
        self._none({"plot_type": "unitcircle", "angles": [30]})
        self._none({"plot_type": "diagram", "shape": "tree",
                    "nodes": [{"id": "a", "text": "函数"},
                              {"id": "b", "text": "定义域", "parent": "a"}]})
        self._none({"plot_type": "mermaid",
                    "code": "graph TD\n  A[读题] --> B[找条件]"})

    def test_garbage_inputs_never_raise(self):
        # 转换永不炸主流程：坏输入安静 None
        for bad in (None, "x", 42, {}, {"plot_type": "function"},
                    {"plot_type": "function", "curves": []},
                    {"plot_type": "geometry", "view": None}):
            self.assertIsNone(BPO.spec_to_ops(bad))


if __name__ == "__main__":
    unittest.main()
