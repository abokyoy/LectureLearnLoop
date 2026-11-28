# -*- coding: utf-8 -*-
"""M4 断言：题目型试卷强制配对路线 C + 答案区附带（课文断粮修复）。

设计权威源：docs/superpowers/specs/2026-11-17-exam-material-forced-pairing-design.md §4.2/§4.3
覆盖：小卷强制转 C 且 R15 双喂（全文+清单共存、"未附"句式不出现）/ 超预算大卷只喂清单 /
R12 point 档+试卷强制对账 / Major-3 混合目标对账只圈试卷条目 /
M-4+Minor-10 非 strict 续生成裸异常降级保 structure / strict 维持整任务失败 /
Major-4 熔断限档（非 strict 缺口>cap 跳过续生成，strict 仍跑满 2 轮）/
积分不足 402 语义不变 / 普通讲义 route A 零回归 /
_mat_block_for_refs：答案区尾挂（课文链）、前置截断（题包链 budget=6000）、
无答案区禁令（R13）、存议口径（R16）、非 exam 输出与现状逐字节一致（Major-5）。
运行方式（server/ 目录）：python -m pytest tests/test_goal_gen_m4_exam_route.py -v
LLM 与转换全打桩，不烧积分；独立随机测试用户，teardown 级联清理。
"""
import io
import json
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

U = "mg4" + uuid.uuid4().hex[:8]
PW = "pass1234"
_MIDS: list[int] = []


def _conn():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


@pytest.fixture(scope="module")
def client():
    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(scope="module")
def au(client):
    r = client.post("/api/auth/register", json={"username": U, "password": PW})
    assert r.status_code == 200, r.get_json()
    from conftest import seed_balance
    seed_balance(r.get_json()["data"]["user_id"])
    yield r.get_json()["data"]


@pytest.fixture(scope="module", autouse=True)
def cleanup(au):
    yield
    conn = _conn()
    uid = str(au["user_id"])
    paths = [r[0] for r in conn.execute(
        "SELECT file_path FROM materials WHERE user_id=?", (uid,)).fetchall()]
    conn.execute("DELETE FROM goal_materials WHERE goal_id IN "
                 "(SELECT id FROM learning_goals WHERE user_id=?)", (uid,))
    conn.execute("DELETE FROM course_lessons WHERE module_id IN "
                 "(SELECT m.id FROM course_modules m JOIN learning_goals g ON m.goal_id=g.id "
                 "WHERE g.user_id=?)", (uid,))
    conn.execute("DELETE FROM course_tests WHERE lesson_id IN "
                 "(SELECT l.id FROM course_lessons l JOIN course_modules m ON l.module_id=m.id "
                 "JOIN learning_goals g ON m.goal_id=g.id WHERE g.user_id=?)", (uid,))
    conn.execute("DELETE FROM course_modules WHERE goal_id IN "
                 "(SELECT id FROM learning_goals WHERE user_id=?)", (uid,))
    conn.execute("DELETE FROM learning_goals WHERE user_id=?", (uid,))
    conn.execute("DELETE FROM materials WHERE user_id=?", (uid,))
    conn.execute("DELETE FROM user_subjects WHERE user_id=?", (uid,))
    conn.commit()
    conn.close()
    for fp in paths:
        try:
            Path(fp).unlink(missing_ok=True)
        except OSError:
            pass


def _h(au):
    return {"Authorization": "Bearer " + au["token"]}


@pytest.fixture()
def sync_convert(monkeypatch):
    """转换同步化替身（同 M2/M3 口径）。"""
    from services import material_service as ms

    def _fake_one(mid, uid, path, kind):
        return path.read_text(encoding="utf-8")
    monkeypatch.setattr(ms, "_convert_one", _fake_one)

    def _sync(mid, user_id, path, kind):
        text = _fake_one(mid, user_id, path, kind)
        with _conn() as conn:
            conn.execute("UPDATE materials SET text_md=?, char_count=?, status='ready' "
                         "WHERE id=?", (text, len(text), mid))
            conn.commit()
    monkeypatch.setattr(ms, "start_convert", _sync)


def _upload(client, au, name, data):
    r = client.post("/api/materials", data={"file": (io.BytesIO(data), name)},
                    headers=_h(au), content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()
    m = r.get_json()["data"]["material"]
    _MIDS.append(m["id"])
    return m


def _submit(client, au, payload):
    r = client.post("/api/course/goals", json=payload, headers=_h(au))
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["task_id"]


def _poll(client, au, task_id, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = client.get(f"/api/course/goals/task/{task_id}",
                       headers=_h(au)).get_json()["data"]["task"]
        if t["status"] in ("done", "error"):
            return t
        time.sleep(0.05)
    raise AssertionError("任务超时未终态")


def _mods(pairs, est=30):
    mods = []
    for mt, lessons in pairs:
        mods.append({"title": mt, "description": "d",
                     "lessons": [{"title": lt, "description": "d", "est_minutes": est,
                                  **({"toc_refs": refs} if refs is not None else {})}
                                 for lt, refs in lessons]})
    while len(mods) < 3:
        mods.append({"title": f"补位模块{len(mods)}", "description": "d",
                     "lessons": [{"title": f"补位课文{len(mods)}-{j}", "description": "d",
                                  "est_minutes": est} for j in range(3)]})
    return json.dumps({"modules": mods}, ensure_ascii=False)


NQ = 6  # 试卷题数（清单条目数）


def _exam_body(nq=NQ):
    """构造真卷形态正文：题目区（分值标注，R11 规则②密度足）+ 尾部独立答案区。"""
    qs = "".join(f"{i}.下列选项中正确的是（2 分）A.甲 B.乙 C.丙 D.丁\n" for i in range(1, nq + 1))
    ans = "".join(f"{i}.答案：B（2 分）\n" for i in range(1, nq + 1))
    return f"一、选择题（共 {nq * 2} 分）\n{qs}\n参考答案\n{ans}"


def _toc_items(nq=NQ):
    return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                 for i in range(1, nq + 1)]}, ensure_ascii=False)


def _full_cover(mid, nq=NQ):
    """9 节课轮转覆盖全部 nq 个清单条目（初构即全覆盖，零续生成）。"""
    return _mods([(f"卷模块{i}", [(f"卷课{i}-{j}",
                                   [f"{mid}:{((i - 1) * 3 + j - 1) % nq + 1}"])
                                  for j in range(1, 4)])
                  for i in range(3)])


# ================================================================ 时长温和超量收敛（实弹 495/555 归因后追加）

class TestFitHours:
    @staticmethod
    def _s(ests):
        return {"modules": [{"title": "m", "description": "d",
                             "lessons": [{"title": f"l{i}", "description": "d",
                                          "est_minutes": e} for i, e in enumerate(ests)]}]}

    def test_mild_overshoot_scaled_into_range(self):
        from services.course_service import _fit_minutes, _check_minutes
        st = self._s([45] * 11)                 # 495 ∈ (405, 607] → 收敛
        _fit_minutes(st, 300)
        _check_minutes(st, 300)                  # 收敛成功不抛
        ls = st["modules"][0]["lessons"]
        assert all(l["est_minutes"] in (15, 30, 45, 60) for l in ls)
        assert sum(l["est_minutes"] for l in ls) <= 405

    def test_far_beyond_still_rejected(self):
        from services.course_service import _fit_minutes, _check_minutes
        import pytest as _pt
        st = self._s([60] * 30)                 # 1800 > 1.5×405 真失控不收
        _fit_minutes(st, 300)
        with _pt.raises(Exception):
            _check_minutes(st, 300)

    def test_in_range_untouched(self):
        from services.course_service import _fit_minutes
        st = self._s([30] * 10)                 # 300 合规→逐字节不动
        before = [l["est_minutes"] for l in st["modules"][0]["lessons"]]
        _fit_minutes(st, 300)
        assert [l["est_minutes"] for l in st["modules"][0]["lessons"]] == before


# ================================================================ 路由与双喂（R11/R15）

class TestRouteExam:
    def test_small_exam_forced_c_dual_feed(self, client, au, sync_convert, monkeypatch):
        """小字数试卷（预算内）→ 强制 C：建清单、课文落 toc_refs；
        R15 双喂：结构 prompt 原文与清单共存，"未附"句式禁出现。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        m = _upload(client, au, "期中语文试卷.txt", _exam_body().encode("utf-8"))
        mid = m["id"]
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return _toc_items()
            return _full_cover(mid)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "吃透期中语文试卷",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done", t
        assert any(s == "资料目录提取" for s, _, _ in cap)     # 预算内也触发懒提取（R5 口径更新）
        sp = [p for s, p, _ in cap if s == "生成课程结构"][0]
        assert "----- 资料开始 -----" in sp and "一、选择题" in sp      # 喂全文
        assert "学习资料目录清单" in sp and f"[{mid}:1]" in sp          # 喂清单
        assert "配对要求" in sp and "未附" not in sp                    # R15 共存口径
        assert "一篇课文可以挂多条清单条目" in sp                # 时长×覆盖冲突消解（实弹 555min 连败归因后追加）
        assert t["coverage_gap"] == []
        assert not any(s == "课程扩展生成" for s, _, _ in cap)           # 全覆盖零续生成
        with _conn() as conn:
            refs = conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m2 ON l.module_id=m2.id WHERE m2.goal_id=?",
                (t["goal"]["id"],)).fetchall()
        assert all(json.loads(r[0]) for r in refs)                      # 课文严格挂配对

    def test_big_exam_over_budget_list_only(self, client, au, sync_convert, monkeypatch):
        """超预算大卷 → 只喂清单不喂全文（"未附"句式在），双喂仅限预算内小卷。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)
        m = _upload(client, au, "期末联考语文试卷.txt", _exam_body().encode("utf-8"))
        mid = m["id"]
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return _toc_items()
            return _full_cover(mid)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "刷透期末大卷",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done", t
        sp = [p for s, p, _ in cap if s == "生成课程结构"][0]
        assert "资料原文因体量过大未附" in sp            # 超预算只喂清单（R15 双喂不触发）
        assert "----- 资料开始 -----" not in sp
        with _conn() as conn:
            refs = conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m2 ON l.module_id=m2.id WHERE m2.goal_id=?",
                (t["goal"]["id"],)).fetchall()
        assert all(json.loads(r[0]) for r in refs)

    def test_plain_lecture_route_a_unchanged(self, client, au, sync_convert, monkeypatch):
        """普通讲义预算内 → route A 零回归：不建清单、无配对、refs 恒空。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        body = "牛顿第二定律：F=ma。应用注意事项三条，第一惯性参考系；第二合力；第三质量。"
        m = _upload(client, au, "物理讲义.txt", body.encode("utf-8"))
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            return _mods([(f"讲模块{i}", [(f"讲课{i}-{j}", None) for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "掌握牛顿定律",
            "material_ids": [m["id"]], "focus_mode": "strict"}))
        assert t["status"] == "done", t
        assert not any(s == "资料目录提取" for s, _, _ in cap)
        sp = [p for s, p, _ in cap if s == "生成课程结构"][0]
        assert "----- 资料开始 -----" in sp and "toc_refs" not in sp and "配对要求" not in sp
        with _conn() as conn:
            refs = conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m2 ON l.module_id=m2.id WHERE m2.goal_id=?",
                (t["goal"]["id"],)).fetchall()
        assert all(json.loads(r[0] or "[]") == [] for r in refs)


# ================================================================ 强制对账（R12/Major-3）

class TestExamAudit:
    def test_point_mode_exam_audit_forced(self, client, au, sync_convert, monkeypatch):
        """point 档 + 试卷：对账升强制（R12），缺口触发续生成并补清。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        m = _upload(client, au, "小测英语试卷.txt", _exam_body(4).encode("utf-8"))
        mid = m["id"]
        cap = []
        state = {"ext": 0}

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                             for i in range(1, 5)]})
            if scene == "生成课程结构":
                return _mods([(f"缺模块{i}", [(f"缺课{i}-{j}", [f"{mid}:1"])
                                              for j in range(1, 4)])
                              for i in range(3)])
            state["ext"] += 1
            return json.dumps({"modules": [{
                "title": f"试卷补模块{state['ext']}", "description": "d",
                "lessons": [{"title": f"试卷补课文{state['ext']}", "description": "d",
                             "est_minutes": 30,
                             "toc_refs": [f"{mid}:{k}" for k in range(2, 5)]}]}]},
                ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "四题试卷全吃透",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done", t
        assert state["ext"] == 1 and t["coverage_gap"] == []      # point 档也自动续生成补清
        assert any(s == "课程扩展生成" for s, _, _ in cap)

    def test_mixed_gap_scope_exam_only(self, client, au, sync_convert, monkeypatch):
        """混合目标：对账只圈试卷条目，讲义缺口不连坐（Major-3）。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        exam = _upload(client, au, "单元试卷.txt", _exam_body(3).encode("utf-8"))
        lect = _upload(client, au, "复习讲义.txt",
                       ("知识点甲的定义；知识点乙的定义；知识点丙的定义。" * 4).encode("utf-8"))
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                if "试卷" in prompt or f"资料内容（单元试卷" in prompt:
                    return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                                 for i in range(1, 4)]})
                return json.dumps({"items": [{"item": f"知识点{w}", "anchor": f"知识点{w}"}
                                             for w in ("甲", "乙", "丙")]})
            # 试卷 3 条全覆盖，讲义只盖第 1 条（2、3 故意留缺）→ 若连坐必有 2 gaps
            return _mods([(f"混模块{i}", [(f"混课{i}-{j}",
                                           [f"{exam['id']}:{(i * 3 + j - 1) % 3 + 1}",
                                            f"{lect['id']}:1"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "试卷讲义混合攻坚",
            "material_ids": [exam["id"], lect["id"]], "focus_mode": "point"}))
        assert t["status"] == "done", t
        assert t["coverage_gap"] == []                            # 讲义缺口不连坐
        assert not any(s == "课程扩展生成" for s, _, _ in cap)

    def test_degrade_non_strict_keeps_structure(self, client, au, sync_convert, monkeypatch):
        """非 strict + exam 续生成裸异常 → 降级：任务成功、structure 保留、gaps 照落（M-4/Minor-10）。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        m = _upload(client, au, "降级试卷.txt", _exam_body(4).encode("utf-8"))
        mid = m["id"]

        def fake(prompt, scene="", uid=None):
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                             for i in range(1, 5)]})
            return _mods([(f"降模块{i}", [(f"降课{i}-{j}", [f"{mid}:1"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)

        def boom(*a, **k):
            raise RuntimeError("provider 挂了")
        monkeypatch.setattr(cs, "generate_course_extension", boom)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "降级链验证",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done", t
        assert len(t["modules"]) >= 3                             # structure 保留
        assert [g["item"] for g in t["coverage_gap"]] == ["第2题", "第3题", "第4题"]

    def test_strict_audit_error_fails_task(self, client, au, sync_convert, monkeypatch):
        """strict + exam 续生成抛错 → 维持现口径：整任务 error 不落脏。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        m = _upload(client, au, "严格试卷.txt", _exam_body(4).encode("utf-8"))
        mid = m["id"]

        def fake(prompt, scene="", uid=None):
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                             for i in range(1, 5)]})
            return _mods([(f"严模块{i}", [(f"严课{i}-{j}", [f"{mid}:1"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)

        def boom(*a, **k):
            raise RuntimeError("provider 挂了")
        monkeypatch.setattr(cs, "generate_course_extension", boom)
        before = _conn().execute("SELECT COUNT(1) FROM learning_goals WHERE user_id=?",
                                 (str(au["user_id"]),)).fetchone()[0]
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "严格档失败链",
            "material_ids": [mid], "focus_mode": "strict"}))
        assert t["status"] == "error" and "provider" in t["error"]
        after = _conn().execute("SELECT COUNT(1) FROM learning_goals WHERE user_id=?",
                                (str(au["user_id"]),)).fetchone()[0]
        assert after == before                                    # 不落脏 goal 行

    def test_circuit_cap_non_strict_and_strict(self, client, au, sync_convert, monkeypatch):
        """熔断限档（Major-4）：非 strict+exam 缺口>cap 跳过续生成直接落 gaps；
        strict 同缺口仍跑满 2 轮。"""
        import config
        from services import course_service as cs
        from services import goal_gen_service as gg
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        monkeypatch.setattr(gg, "AUDIT_CAP", 2)                   # 缩小上限便于触达
        nq = 5
        m = _upload(client, au, "熔断试卷.txt", _exam_body(nq).encode("utf-8"))
        mid = m["id"]
        calls = {"ext": 0}

        def fake(prompt, scene="", uid=None):
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": f"第{i}题", "anchor": f"{i}.下列选项"}
                                             for i in range(1, nq + 1)]})
            return _mods([(f"熔模块{i}", [(f"熔课{i}-{j}", [f"{mid}:1"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)

        def ext_stub(*a, **k):
            calls["ext"] += 1
            return {"modules": [{"title": f"熔补{calls['ext']}", "description": "d",
                                 "lessons": [{"title": f"熔补课文{calls['ext']}",
                                              "description": "d", "est_minutes": 30,
                                              "toc_refs": [f"{mid}:2"]}]}]}
        monkeypatch.setattr(cs, "generate_course_extension", ext_stub)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "熔断档验证",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done", t
        assert calls["ext"] == 0                                  # 缺口4>cap2 → 熔断零续生成
        assert len(t["coverage_gap"]) == nq - 1
        calls["ext"] = 0
        t2 = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "严格熔断对照",
            "material_ids": [mid], "focus_mode": "strict"}))
        assert t2["status"] == "done", t2
        assert calls["ext"] == 2                                  # strict 不受熔断，跑满 2 轮


# ================================================================ 积分语义（402 不变）

class TestCreditsSemantics:
    def test_exam_chain_credits_error_semantics(self, client, au, sync_convert, monkeypatch):
        """试卷链目录提取积分不足 → 任务 error + credits_insufficient（绝不吞）。"""
        import config
        import credits_service as cr
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        # 正文加唯一尾注：避免 content_hash 去重命中其他用例资料行（toc_json 缓存会
        # 绕过目录提取 fake，导致抛错不发生）
        m = _upload(client, au, "积分试卷.txt",
                    (_exam_body(3) + f"尾注{uuid.uuid4().hex}").encode("utf-8"))

        def fake(prompt, scene="", uid=None):
            if scene == "资料目录提取":
                raise cr.InsufficientCreditsError(0.5)
            return _full_cover(m["id"])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "积分拦截验证",
            "material_ids": [m["id"]], "focus_mode": "point"}))
        assert t["status"] == "error" and t.get("credits_insufficient") is True


# ================================================================ _mat_block_for_refs（§4.3）

class TestMatBlockAnswers:
    @pytest.fixture()
    def store(self, monkeypatch):
        """materials 打桩：纯内存 dict，get_material/excerpt_for_ref 替身。"""
        from services import material_service as ms
        db = {}
        monkeypatch.setattr(ms, "get_material",
                            lambda mid, uid, with_text=False: dict(
                                db[mid], id=mid) if mid in db else None)
        monkeypatch.setattr(ms, "excerpt_for_ref",
                            lambda m, n: f"〈{m['title']}·{n}原文段〉"
                                         + "摘录内容。" * 20)
        yield db

    def _refs(self, *pairs):
        return [f"{mid}:{n}" for mid, n in pairs]

    def test_exam_answer_attached_lesson_chain(self, store):
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "期中语文试卷", "status": "ready",
                    "text_md": _exam_body()}
        b = _mat_block_for_refs(self._refs((1, 1)), "u")
        assert "参考答案区" in b and "1.答案：B" in b and "期中语文试卷" in b
        assert "此答案存议" in b                                  # R16 口径在
        assert len(b) <= 12000 + 200                              # 现帽口径

    def test_exam_without_answer_block_prohibition(self, store):
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "无答案小卷", "status": "ready",
                    "text_md": "1.选择题（2 分）\n2.选择题（2 分）\n" * 8}
        b = _mat_block_for_refs(self._refs((1, 1)), "u")
        assert "未识别到参考答案区" in b and "不得自编标准答案" in b

    def test_pack_chain_head_prepended(self, store):
        """题包链 budget=6000：答案区前置 ≤2500、总长 ≤6000、answer_index 约束在。"""
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "前置试卷", "status": "ready",
                    "text_md": _exam_body(30) + "答" * 500}
        b = _mat_block_for_refs(self._refs((1, 1), (1, 2)), "u", budget=6000)
        assert len(b) <= 6000
        assert "参考答案区" in b[:2600]                           # 前置而非尾挂
        assert b.index("参考答案区") < b.index("条目1")            # 答案区在题干之前
        assert "answer_index 必须与此区一致" in b and "此答案存议" in b

    def test_pack_chain_no_answer_byte_identical(self, store):
        """题包链无答案区：输出与现状逐字节一致（= 摘录 join 截 budget）。"""
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "普通讲义", "status": "ready", "text_md": "纯讲义正文。" * 100}
        b = _mat_block_for_refs(self._refs((1, 1), (1, 2)), "u", budget=6000)
        from services import material_service as ms
        m = ms.get_material(1, "u", with_text=True)
        assert b == ("\n\n".join(f"【普通讲义·条目{n}】{ms.excerpt_for_ref(m, n)}"
                                 for n in (1, 2)))[:6000]

    def test_lesson_chain_byte_identical_non_exam(self, store):
        """课文链非 exam（多条目）：输出与现状逐字节一致（Major-5）。"""
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "长讲义", "status": "ready", "text_md": "x" * 9000}
        refs = self._refs(*[(1, n) for n in range(1, 9)])
        b = _mat_block_for_refs(refs, "u")
        assert b == "\n\n".join(f"【长讲义·条目{n}】〈长讲义·{n}原文段〉" + "摘录内容。" * 20
                                for n in range(1, 9))
        assert "参考答案" not in b and "不得自编" not in b

    def test_mixed_exam_plus_lecture(self, store):
        """混合：试卷份带答案区，讲义份摘录零变化。"""
        from routes_courses import _mat_block_for_refs
        store[1] = {"title": "混测语文试卷", "status": "ready", "text_md": _exam_body()}
        store[2] = {"title": "配套讲义", "status": "ready", "text_md": "讲义内容若干。" * 50}
        b = _mat_block_for_refs(self._refs((1, 1), (2, 1)), "u")
        assert "资料「混测语文试卷」·参考答案区" in b
        assert "【配套讲义·条目1】" in b and "「配套讲义」·参考答案区" not in b

    def test_extreme_squeeze_keeps_answer(self, store, monkeypatch):
        """极端挤条目（Major-5 写死路径）：摘录撑满现帽时截尾让位，答案区保底出现。"""
        from routes_courses import _mat_block_for_refs
        from services import material_service as ms
        monkeypatch.setattr(ms, "excerpt_for_ref",
                            lambda m, n: "长" * 2400)           # 逼近 TOC_EXCERPT_MAX
        store[1] = {"title": "挤位试卷", "status": "ready", "text_md": _exam_body()}
        b = _mat_block_for_refs(self._refs(*[(1, n) for n in range(1, 9)]), "u")
        assert "参考答案区" in b and "1.答案：B" in b
        assert len(b) <= 12004
