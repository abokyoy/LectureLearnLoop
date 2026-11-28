# -*- coding: utf-8 -*-
"""course_service 课程结构生成与校验断言（LLM 全部 monkeypatch，不烧积分）。

运行方式（server/ 目录）：python -m pytest tests/test_course_gen.py -v
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import course_service as cs  # noqa: E402


def _mods(nm=4, nl=4):
    return {"modules": [{"title": f"模块{i}", "description": f"说明{i}",
                         "lessons": [{"title": f"课文{i}-{j}", "description": "d",
                                      "est_minutes": 30} for j in range(nl)]}
                        for i in range(nm)]}


def test_validate_ok():
    out = cs.validate_course_structure(_mods())
    assert len(out["modules"]) == 4
    assert out["modules"][0]["lessons"][0]["est_minutes"] == 30
    assert out["modules"][0]["description"] == "说明0"


def test_validate_defaults():
    d = {"modules": [{"title": "m%d" % i,
                      "lessons": [{"title": "l%d-%d" % (i, j)} for j in range(3)]} for i in range(3)]}
    out = cs.validate_course_structure(d)
    assert out["modules"][0]["lessons"][0]["est_minutes"] == 30
    assert out["modules"][0]["lessons"][0]["description"] == ""
    assert out["modules"][0]["description"] == ""


@pytest.mark.parametrize("bad", [
    {},
    {"modules": []},
    {"modules": [{"title": "m", "lessons": []}] * 3},
    {"modules": [{"title": "", "lessons": [{"title": "l", "est_minutes": 30}] * 3}] * 3},
    # 2026-11-17 用户裁定课文下限 3→1：改为上限越界（单模块 9 篇）仍必拒
    {"modules": [{"title": "m%d" % i, "lessons": [{"title": "l%d-%d" % (i, j)}
                 for j in range(9)]} for i in range(3)]},
    {"modules": [{"title": "m%d" % i, "lessons": [{"title": "l%d" % i}] * 3} for i in range(9)]},
    "not a dict",
])
def test_validate_reject(bad):
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(bad)


def test_validate_single_lesson_module_ok():
    """2026-11-17 用户裁定：冲刺类模块只含 1 篇课文合理，不得再判死。"""
    d = {"modules": [{"title": "m%d" % i,
                      "lessons": [{"title": "l%d-1" % i, "est_minutes": 30}]
                      + [{"title": "l%d-%d" % (i, j), "est_minutes": 30} for j in range(2, 4)]}
                     for i in range(3)]}
    d["modules"][2]["lessons"] = [{"title": "l2-1", "est_minutes": 30}]  # 单课文模块
    out = cs.validate_course_structure(d)
    assert len(out["modules"][2]["lessons"]) == 1


def test_validate_est_whitelist():
    d = _mods()
    d["modules"][0]["lessons"][0]["est_minutes"] = 37
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(d)


def test_validate_dup_title():
    d = _mods()
    d["modules"][1]["lessons"][0]["title"] = d["modules"][0]["lessons"][0]["title"]
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(d)


def test_extract_json_fenced():
    assert cs.extract_json("```json\n{\"a\": 1}\n```") == {"a": 1}
    assert cs.extract_json("前缀废话\n{\"a\": 2}\n后缀废话") == {"a": 2}
    with pytest.raises(ValueError):
        cs.extract_json("彻底不是 JSON")


def test_generate_retry_then_fail(monkeypatch):
    calls = []

    def fake(prompt, scene="", uid=None):
        calls.append(prompt)
        return "not json"
    monkeypatch.setattr(cs, "_llm", fake)
    with pytest.raises(cs.CourseError):
        cs.generate_course_structure("学机器学习", "机器学习", [])
    # 2026-11-17 用户裁定：中间错误系统内消化，首次+3 次重试全部用尽才败
    assert len(calls) == cs.STRUCTURE_ATTEMPTS
    assert "上一次输出不合法" in calls[1] and "上一次输出不合法" in calls[-1]


def test_generate_retries_until_success(monkeypatch):
    """前三次全非法、第四次改对 → 必须自愈成功，界面不得见中间错误。"""
    calls = []

    def fake(prompt, scene="", uid=None):
        calls.append(prompt)
        if len(calls) < cs.STRUCTURE_ATTEMPTS:
            return "not json"
        return json.dumps(_mods())
    monkeypatch.setattr(cs, "_llm", fake)
    out = cs.generate_course_structure("学机器学习", "机器学习", [])
    assert out["modules"][0]["title"] == "模块0"
    assert len(calls) == cs.STRUCTURE_ATTEMPTS


def test_hours_bounds_tolerance_and_cap():
    """±35% 容差（2026-11-17 裁定）；超长时长 lo 夹到结构可达上限（评审修R2 不变）；
    2026-11-24 起入参为分钟（自由输入，不再小时×60）。"""
    assert cs._minutes_bounds(300) == (300, 195, 405)
    cap = cs.MODULE_MAX * cs.LESSON_MAX * max(cs.EST_CHOICES)
    assert cs._minutes_bounds(6000) == (6000, cap, 8100)


# ------------------------------------------- 单节课形态（2026-11-24 用户裁定）

def test_single_prompt_and_module_range():
    """单节课：提示词含专项指令且模块区间降到 1；validate 只收 1 模块。"""
    p = cs._build_structure_prompt("目标", "学科", [], study_minutes=30,
                                   course_kind=cs.KIND_SINGLE)
    assert "单节课要求" in p and "30 分钟" in p and "1~1 个" in p  # 提示词与 validate 同口径（评审修R1）
    one_mod = {"modules": [{"title": "主题", "description": "d",
                            "lessons": [{"title": "主题（第1节）", "description": "d",
                                         "est_minutes": 30}]}]}
    st = cs.validate_course_structure(one_mod, module_range=cs.SINGLE_MODULE_RANGE)
    assert len(st["modules"]) == 1
    import pytest as _pt
    with _pt.raises(cs.CourseError):
        cs.validate_course_structure(_mods(), module_range=cs.SINGLE_MODULE_RANGE)


def test_single_generate_small_minutes(monkeypatch):
    """15 分钟单节课全链路：1 模块×1 课×est15 过硬校验（老逻辑 3 模块下限必死）。"""
    def fake(prompt, scene="", uid=None):
        return json.dumps({"modules": [{"title": "入门", "description": "d",
                                        "lessons": [{"title": "入门（第1节）",
                                                     "description": "d",
                                                     "est_minutes": 15}]}]})
    monkeypatch.setattr(cs, "_llm", fake)
    out = cs.generate_course_structure("十分钟学会冒泡", "X科", [],
                                       study_minutes=15,
                                       course_kind=cs.KIND_SINGLE)
    assert len(out["modules"]) == 1 and out["modules"][0]["lessons"][0]["est_minutes"] == 15


def test_system_minutes_below_one_hour_still_needs_three_modules(monkeypatch):
    """体系化口径零回归：不传 course_kind 时模块数仍须 3~8。"""
    def fake(prompt, scene="", uid=None):
        return json.dumps({"modules": [{"title": "只一个", "description": "d",
                                        "lessons": [{"title": "课", "description": "d",
                                                     "est_minutes": 30}]}]})
    monkeypatch.setattr(cs, "_llm", fake)
    import pytest as _pt
    with _pt.raises(cs.CourseError):
        cs.generate_course_structure("目标四个字", "X科", [])


def test_generate_fenced_json(monkeypatch):
    def fake(prompt, scene="", uid=None):
        return "```json\n" + json.dumps(_mods()) + "\n```"
    monkeypatch.setattr(cs, "_llm", fake)
    out = cs.generate_course_structure("学机器学习", "机器学习", ["过拟合"])
    assert out["modules"][0]["title"] == "模块0"
    assert len(out["modules"][0]["lessons"]) == 4


def test_generate_prompt_contains_context(monkeypatch):
    cap = []

    def fake(prompt, scene="", uid=None):
        cap.append(prompt)
        return json.dumps(_mods())
    monkeypatch.setattr(cs, "_llm", fake)
    cs.generate_course_structure("我想学X", "X科", ["知识点甲"])
    assert "我想学X" in cap[0] and "X科" in cap[0] and "知识点甲" in cap[0]
