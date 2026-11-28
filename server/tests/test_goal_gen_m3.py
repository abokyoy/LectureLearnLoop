# -*- coding: utf-8 -*-
"""M3 断言：清单配对路线 C 全链（目录懒提取 + A/C 自动路由 + 严格档对账 + 时长硬校验 + 一键补齐）。

设计权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md §5.2/§5.3/§9
覆盖：ensure_toc 分片提取/缓存/失败不缓存（R5）/ excerpt_for_ref 锚点切片 /
预算上下自动路由 A、C（R1/R4）/ toc_refs 合法性校验与重试 / 严格档逐节对账
续生成 ≤2 轮后接受+明示（R8）/ point 档对账非强制（§8）/ sum(est) ±35% 硬校验（R6）/
complete-coverage 补齐闭环与编号锁定（R8）/ 后台链计费 uid 贯通。
运行方式（server/ 目录）：python -m pytest tests/test_goal_gen_m3.py -v
LLM 与转换全打桩，不烧积分；独立随机测试用户，teardown 级联清理。
"""
import io
import json
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

U = "mg3" + uuid.uuid4().hex[:8]
PW = "pass1234"
_MIDS: list[int] = []
_GIDS: list[int] = []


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
    seed_balance(r.get_json()["data"]["user_id"])  # 受理层积分预检闸需余额>0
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
    """转换同步化替身（同 M2 口径）：txt/md 直接给可断言文字并置 ready。"""
    from services import material_service as ms

    def _fake_one(mid, uid, path, kind):
        return "【转换正文】" + path.read_text(encoding="utf-8")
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
    """构造合法课程结构 JSON：pairs=[(模块题, [(课文题, [refs] 或 None)])]，不足 3 模块自动补齐。

    补位模块只在纯 refs 场景（route A / 无 ref_valid）下合法；对账用例一律显式给满 3 模块。"""
    mods = []
    for mt, lessons in pairs:
        mods.append({"title": mt, "description": "d",
                     "lessons": [{"title": lt, "description": "d", "est_minutes": est,
                                  **({"toc_refs": refs} if refs is not None else {})}
                                 for lt, refs in lessons]})
    while len(mods) < 3:  # 结构校验下限 3 模块
        mods.append({"title": f"补位模块{len(mods)}", "description": "d",
                     "lessons": [{"title": f"补位课文{len(mods)}-{j}", "description": "d",
                                  "est_minutes": est} for j in range(3)]})
    return json.dumps({"modules": mods}, ensure_ascii=False)


# ================================================================ 目录懒提取（R5）

class TestTocExtract:
    def test_chunked_extract_and_cache(self, client, au, sync_convert, monkeypatch):
        """分片提取：3 片 3 次调用、off 按片起点；结果缓存后二次调用零 LLM。"""
        import config
        from services import course_service as cs
        from services import material_service as ms
        monkeypatch.setattr(config, "TOC_CHUNK_CHARS", 1200)
        text = "x" * 1200 + "y" * 1200 + "z" * 400
        m = _upload(client, au, "大资料.txt", text.encode("utf-8"))
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            k = len(cap)
            a = ("xxxx", "yyyy", "zzzz")[k - 1]
            return json.dumps({"items": [{"item": f"条目{k}", "anchor": a}]})
        monkeypatch.setattr(cs, "_llm", fake)
        row = ms.get_material(m["id"], str(au["user_id"]), with_text=True)
        items = ms.ensure_toc(row, str(au["user_id"]))
        assert len(cap) == 3 and [it["off"] for it in items] == [0, 1200, 2400]
        assert all(s == "资料目录提取" and u == str(au["user_id"]) for s, _, u in cap)
        # 缓存生效：重读行再提取，不再调用 LLM
        row2 = ms.get_material(m["id"], str(au["user_id"]), with_text=True)
        assert ms.ensure_toc(row2, str(au["user_id"])) == items
        assert len(cap) == 3

    def test_extract_fail_not_cached(self, client, au, sync_convert, monkeypatch):
        """提取输出非法：抛错且不缓存（§8：下次自动重试）。"""
        from services import course_service as cs
        from services import material_service as ms
        m = _upload(client, au, "坏料.txt", b"some text body")
        monkeypatch.setattr(cs, "_llm", lambda p, scene="", uid=None: "垃圾输出")
        row = ms.get_material(m["id"], str(au["user_id"]), with_text=True)
        with pytest.raises(RuntimeError):
            ms.ensure_toc(row, str(au["user_id"]))
        with _conn() as conn:
            assert not conn.execute("SELECT toc_json FROM materials WHERE id=?",
                                    (m["id"],)).fetchone()[0]

    def test_excerpt_slices(self, monkeypatch):
        """纯函数锚点切片：区间=本锚到下一锚；越界/缺清单降级空串。"""
        from services import material_service as ms
        text = "AAA甲乙丙开始BBB丁戊己开始CCC尾部内容"
        items = [{"item": "甲专题", "anchor": "甲乙丙开始", "off": 0},
                 {"item": "丁专题", "anchor": "丁戊己开始", "off": 0}]
        m = {"text_md": text, "toc_json": json.dumps(items)}
        assert ms.excerpt_for_ref(m, 1) == "甲乙丙开始BBB"
        assert ms.excerpt_for_ref(m, 2).startswith("丁戊己开始")
        assert ms.excerpt_for_ref(m, 3) == ""   # 越界
        assert ms.excerpt_for_ref({"text_md": text, "toc_json": ""}, 1) == ""


# ================================================================ A/C 自动路由（R1/R4）

class TestRouteAC:
    def test_small_material_full_inject(self, client, au, sync_convert, monkeypatch):
        """预算内 → 路线 A：prompt 塞原文、无配对要求、课文 toc_refs 恒空。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10_000_000)
        m = _upload(client, au, "小料.txt", "简历要点：主导 Flask 项目".encode("utf-8"))
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            return _mods([("模块一", [("课A", None), ("课B", None), ("课C", None)]),
                          ("模块二", [("课D", None), ("课E", None), ("课F", None)]),
                          ("模块三", [("课G", None), ("课H", None), ("课I", None)])])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "掌握后端面试",
            "material_ids": [m["id"]], "focus_mode": "strict"}))
        assert t["status"] == "done", t
        assert "----- 资料开始 -----" in cap[0][1] and "toc_refs" not in cap[0][1]
        with _conn() as conn:
            refs = conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m2 ON l.module_id=m2.id WHERE m2.goal_id=?",
                (t["goal"]["id"],)).fetchall()
        assert all(json.loads(r[0] or "[]") == [] for r in refs)  # 全塞路线无配对：恒空列表

    def test_over_budget_route_c(self, client, au, sync_convert, monkeypatch):
        """超预算 → 路线 C：喂清单不喂原文，课文落 toc_refs，全覆盖零对账调用。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)  # 任何资料都超预算
        body = "反问环节怎么问；项目经历深挖；薪资谈判策略。"
        m = _upload(client, au, "题库.txt", body.encode("utf-8"))
        mid = m["id"]
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [
                    {"item": "反问环节", "anchor": "反问环节怎么问"},
                    {"item": "项目经历", "anchor": "项目经历深挖"},
                    {"item": "薪资谈判", "anchor": "薪资谈判策略"}]})
            return _mods([(f"配模块{i}", [(f"配课{i}-{j}",
                                           [f"{mid}:{(i * 3 + j - 1) % 3 + 1}"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "刷透面试题库",
            "material_ids": [mid], "focus_mode": "strict"}))
        assert t["status"] == "done", t
        assert t["coverage_gap"] == []
        struct_prompt = [p for s, p, _ in cap if s == "生成课程结构"][0]
        assert "资料目录清单" in struct_prompt and "----- 资料开始" not in struct_prompt
        assert f"[{mid}:1]" in struct_prompt and "严格档" in struct_prompt
        assert any(s == "资料目录提取" for s, _, _ in cap)
        assert not any(s == "课程扩展生成" for s, _, _ in cap)  # 全覆盖 → 零续生成
        with _conn() as conn:
            refs = {r[0] for r in conn.execute(
                "SELECT l.toc_refs FROM course_lessons l "
                "JOIN course_modules m2 ON l.module_id=m2.id WHERE m2.goal_id=?",
                (t["goal"]["id"],)).fetchall()}
        assert all(json.loads(x) for x in refs)  # 全部非空合法编号列表

    def test_bad_ref_retried_once(self, client, au, sync_convert, monkeypatch):
        """toc_refs 编号非法 → 拒收重试 1 次（LLM 输出不可信原则）。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)
        m = _upload(client, au, "料.txt", "内容一；内容二。".encode("utf-8"))
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": "内容一", "anchor": "内容一"},
                                             {"item": "内容二", "anchor": "内容二"}]})
            mid = m["id"]
            if len([1 for s, _, _ in cap if s == "生成课程结构"]) == 1:
                return _mods([(f"坏模块{i}", [(f"坏课{i}-{j}",
                                               [f"{mid}:9"]) for j in range(1, 4)])
                              for i in range(3)])
            return _mods([(f"好模块{i}", [(f"好课{i}-{j}",
                                           [f"{mid}:{(i * 3 + j - 1) % 2 + 1}"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "过两内容关",
            "material_ids": [m["id"]], "focus_mode": "point"}))
        assert t["status"] == "done", t
        prompts = [p for s, p, _ in cap if s == "生成课程结构"]
        assert len(prompts) == 2 and "上一次输出不合法" in prompts[1]


# ================================================================ 严格档对账（R8）

class TestAuditGap:
    def test_strict_gap_two_rounds_then_accept(self, client, au, sync_convert, monkeypatch):
        """4 条清单只盖第 1 条 → 续生成 2 轮各补 1 条 → 残余 1 条入 coverage_gap 明示。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)
        m = _upload(client, au, "四料.txt", "要点一；要点二；要点三；要点四。".encode("utf-8"))
        mid = m["id"]
        cap = []
        state = {"ext": 0}

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": n, "anchor": n}
                                             for n in ("要点一", "要点二", "要点三", "要点四")]})
            if scene == "生成课程结构":
                return _mods([(f"主模块{i}", [(f"主课{i}-{j}", [f"{mid}:1"])
                                              for j in range(1, 4)])
                              for i in range(3)])
            state["ext"] += 1
            cov = f"{mid}:{state['ext'] + 1}"  # 每轮只补一条 → 两轮后仍缺要点三
            return json.dumps({"modules": [{
                "title": f"补齐模块{state['ext']}", "description": "d",
                "lessons": [{"title": f"补齐课文{state['ext']}", "description": "d",
                             "est_minutes": 30, "toc_refs": [cov]}]}]},
                ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "三个要点全覆盖",
            "material_ids": [mid], "focus_mode": "strict"}))
        assert t["status"] == "done", t
        assert state["ext"] == 2                     # AUDIT_ROUNDS=2 上限
        assert [g["item"] for g in t["coverage_gap"]] == ["要点四"]
        ext_prompts = [p for s, p, _ in cap if s == "课程扩展生成"]
        assert "补齐要求" in ext_prompts[0] and f"[{mid}:2]" in ext_prompts[0]
        assert f"[{mid}:3]" in ext_prompts[1]
        with _conn() as conn:
            gap = conn.execute("SELECT coverage_gap FROM learning_goals WHERE id=?",
                               (t["goal"]["id"],)).fetchone()[0]
        assert json.loads(gap)[0]["item"] == "要点四"

    def test_point_mode_audit_optional(self, client, au, sync_convert, monkeypatch):
        """point 档走 C 但对账非强制（§8）：缺覆盖也零续生成、gap 恒空。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)
        m = _upload(client, au, "两料.txt", "范围甲；范围乙。".encode("utf-8"))
        mid = m["id"]
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": "范围甲", "anchor": "范围甲"},
                                             {"item": "范围乙", "anchor": "范围乙"}]})
            return _mods([(f"点模块{i}", [(f"点课{i}-{j}", [f"{mid}:1"])
                                          for j in range(1, 4)])
                          for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "以点带面学范围",
            "material_ids": [mid], "focus_mode": "point"}))
        assert t["status"] == "done" and t["coverage_gap"] == []
        assert not any(s == "课程扩展生成" for s, _, _ in cap)

    def test_hours_reject_then_fix(self, client, au, sync_convert, monkeypatch):
        """R6 硬校验：sum(est)=270∉390~810 → 第一次拒收，第二次 9 课×60=540 落区间内。
        老入参 study_hours（小时）兼容路径一并回归（2026-11-24 分钟改造后）。"""
        from services import course_service as cs
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append(prompt)
            est = 30 if len(cap) == 1 else 60  # 1 次 270 分钟（9 课×30）；2 次 540 ∈ [390,810]
            return _mods([(f"时模块{i}", [(f"时课{i}-{j}", None) for j in range(1, 4)])
                          for i in range(3)], est=est)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "时长学科", "goal_text": "十小时精准体量",
            "study_hours": 10}))
        assert t["status"] == "done", t
        assert len(cap) == 2 and "总时长不合规" in cap[1]

    def test_hours_twice_bad_task_error(self, client, au, sync_convert, monkeypatch):
        """全部重试都不合时长 → 任务 error，不落脏 goal 行。"""
        from services import course_service as cs
        monkeypatch.setattr(cs, "_llm", lambda p, scene="", uid=None: _mods(
            [(f"歪模块{i}", [(f"歪课{i}-{j}", None) for j in range(1, 4)])
             for i in range(3)], est=15))  # 135 分钟，远低于 390
        before = _conn().execute("SELECT COUNT(1) FROM learning_goals WHERE user_id=?",
                                 (str(au["user_id"]),)).fetchone()[0]
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "时长学科2", "goal_text": "体量必须达标",
            "study_minutes": 600}))
        assert t["status"] == "error" and "总时长不合规" in t["error"]
        after = _conn().execute("SELECT COUNT(1) FROM learning_goals WHERE user_id=?",
                                (str(au["user_id"]),)).fetchone()[0]
        assert after == before


# ================================================================ 一键补齐（R8）

class TestCompleteCoverage:
    def _make_gap_goal(self, client, au, monkeypatch):
        """造 route C strict 缺口目标：清单 4 条、初构只盖第 1 条、对账 2 轮各补 1 条，
        残余「考点丁」入 coverage_gap（R8 明示 + 一键补齐入口）。"""
        import config
        from services import course_service as cs
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 1)
        m = _upload(client, au, "缺口料.txt", "考点甲；考点乙；考点丙；考点丁。".encode("utf-8"))
        mid = m["id"]
        cap = []
        state = {"ext": 0}

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            if scene == "资料目录提取":
                return json.dumps({"items": [{"item": n, "anchor": n}
                                             for n in ("考点甲", "考点乙", "考点丙", "考点丁")]})
            if scene == "生成课程结构":
                return _mods([(f"缺模块{i}", [(f"缺课{i}-{j}", [f"{mid}:1"])
                                              for j in range(1, 4)])
                              for i in range(3)])
            # 对账续生成轮：每轮只补一条缺口（合法递减），两轮后仍剩考点丁
            state["ext"] += 1
            return json.dumps({"modules": [{
                "title": f"对账补模块{state['ext']}", "description": "d",
                "lessons": [{"title": f"对账补课文{state['ext']}", "description": "d",
                             "est_minutes": 30,
                             "toc_refs": [f"{mid}:{state['ext'] + 1}"]}]}]},
                ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        t = _poll(client, au, _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "补齐考点丁",
            "material_ids": [mid], "focus_mode": "strict"}))
        assert t["status"] == "done", t
        assert [g["item"] for g in t["coverage_gap"]] == ["考点丁"]
        return t, mid, cap

    def test_complete_coverage_clears_gap(self, client, au, sync_convert, monkeypatch):
        """补齐成功：追加新模块、gap 清空、旧课文不动、补齐 prompt 只喂缺口编号。"""
        from services import course_service as cs
        t, mid, gen_cap = self._make_gap_goal(client, au, monkeypatch)
        gid = t["goal"]["id"]
        before_titles = {mo["title"] for mo in t["modules"]}
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append((scene, prompt, uid))
            return json.dumps({"modules": [{
                "title": "补盖模块", "description": "d",
                "lessons": [{"title": "补盖课文", "description": "d", "est_minutes": 30,
                             "toc_refs": [f"{mid}:4"]}]}]}, ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        r = client.post(f"/api/course/goals/{gid}/complete-coverage", json={},
                        headers=_h(au))
        assert r.status_code == 200, r.get_json()
        d = r.get_json()["data"]
        assert d["goal"]["coverage_gap"] == []
        assert "补齐要求" in cap[0][1] and f"[{mid}:4]" in cap[0][1]
        new_titles = {mo["title"] for mo in d["modules"]}
        assert before_titles < new_titles and "补盖模块" in new_titles

    def test_complete_coverage_locked_refs_and_400(self, client, au, sync_convert, monkeypatch):
        """补齐编号只能引用缺口：引用已覆盖条目 → 502 拒收不落库；无 gap 目标 400。"""
        from services import course_service as cs
        t, mid, _ = self._make_gap_goal(client, au, monkeypatch)
        gid = t["goal"]["id"]
        calls = {"n": 0}

        def fake(prompt, scene="", uid=None):
            if scene != "课程扩展生成":
                # 后续无资料普通目标的结构生成照常给合法结构（route A 免 refs）
                return _mods([(f"常规模块{i}", [(f"常规课{i}-{j}", None)
                                               for j in range(1, 4)])
                              for i in range(3)])
            calls["n"] += 1
            return json.dumps({"modules": [{
                "title": f"违规补盖{calls['n']}", "description": "d",
                "lessons": [{"title": f"违规课文{calls['n']}", "description": "d",
                             "est_minutes": 30, "toc_refs": [f"{mid}:1"]}]}]},
                ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        r = client.post(f"/api/course/goals/{gid}/complete-coverage", json={},
                        headers=_h(au))
        assert r.status_code == 502 and "toc_refs 编号非法" in r.get_json()["error"]
        assert calls["n"] == cs.STRUCTURE_ATTEMPTS  # 拒收附纠正重试，用尽才败（2026-11-17 裁定）
        with _conn() as conn:
            assert conn.execute("SELECT title FROM course_modules WHERE goal_id=? AND title LIKE ?",
                                (gid, "违规补盖%")).fetchone() is None
        # 无缺口的目标：400
        plain = _poll(client, au, _submit(client, au, {
            "subject_name": "普通学科", "goal_text": "无资料无缺口"}))
        assert plain["status"] == "done"
        r = client.post(f"/api/course/goals/{plain['goal']['id']}/complete-coverage",
                        json={}, headers=_h(au))
        assert r.status_code == 400 and "没有待补齐" in r.get_json()["error"]


# ================================================================ 进度爬坡与提取超时
# （2026-11-18 用户裁定：GLM 拥堵时 15% 卡近 10 分钟像死机；300s 提前掐线
# 整段重跑更慢——清单提取阶段双心跳爬坡 + 目录提取场景超时单独放宽）

class TestProgressRamp:
    def test_ensure_toc_beat_carries_piece_progress(self, client, au, sync_convert, monkeypatch):
        """分片心跳带参：每片完成按 beat(已完成片数, 总片数) 报一次。"""
        import config
        from services import course_service as cs
        from services import material_service as ms
        monkeypatch.setattr(config, "TOC_CHUNK_CHARS", 1200)
        m = _upload(client, au, "心跳料.txt", ("t" * 2800).encode("utf-8"))
        monkeypatch.setattr(cs, "_llm", lambda p, scene="", uid=None: json.dumps(
            {"items": [{"item": "条目", "anchor": "tttt"}]}))
        row = ms.get_material(m["id"], str(au["user_id"]), with_text=True)
        beats = []
        ms.ensure_toc(row, str(au["user_id"]), beat=lambda d, n: beats.append((d, n)))
        assert beats == [(1, 3), (2, 3), (3, 3)]
        # 不传 beat 的旧调用方不受影响（缓存已写入，重提取零调用）
        assert len(ms.ensure_toc(row, str(au["user_id"]))) == 3

    def test_pool_beat_maps_global_fraction(self, monkeypatch):
        """多资料折算：全局完成度 = (资料序号 + 片内比例) / 资料总数。"""
        from services import goal_gen_service as ggs
        from services import material_service as ms
        mdicts = [{"id": 1, "title": "A"}, {"id": 2, "title": "B"}]

        def fake_toc(m, uid, beat=None):
            if beat:
                beat(1, 2)   # 每资料 2 片先完成第 1 片
                beat(2, 2)
            return [{"item": "x", "anchor": "", "off": 0}]
        monkeypatch.setattr(ms, "ensure_toc", fake_toc)
        rec = []
        pool = ggs._build_toc_pool(mdicts, "u", beat=rec.append)
        assert len(pool) == 2
        # 资料1：(0+0.5)/2=0.25 → (0+1)/2=0.5；资料2：0.75 → 1.0
        assert [round(v, 4) for v in rec] == [0.25, 0.5, 0.75, 1.0]

    def test_ramp_climb_cap_and_monotonic(self):
        """_Ramp 三条铁律：定时缓爬、封顶不越界、跳位只升不降；stop 后静止。"""
        from services import goal_gen_service as ggs
        tid = ggs._reg.create("ramp_u")
        try:
            r = ggs._Ramp(tid, 15, 18, every=0.02)
            r.start()
            r.frac(2.0)                       # 越界入参夹到上限
            assert ggs._reg.get(tid, "ramp_u")["pct"] == 18
            time.sleep(0.1)
            assert ggs._reg.get(tid, "ramp_u")["pct"] == 18   # 封顶不再动
            r.frac(0.1)                       # 回跳被拒：单调不降
            assert ggs._reg.get(tid, "ramp_u")["pct"] == 18
            r.stop()
        finally:
            ggs._reg.finish(tid, "done", user_id="ramp_u")

    def test_ramp_time_climb_with_block(self):
        """without frac 的纯时间爬坡：with 退出后线程停，pct 高于起点且不越 hi。"""
        from services import goal_gen_service as ggs
        tid = ggs._reg.create("ramp_u2")
        try:
            with ggs._Ramp(tid, 15, 29, every=0.02) as r:
                time.sleep(0.15)
            p1 = ggs._reg.get(tid, "ramp_u2")["pct"]
            assert 15 < p1 <= 29
            time.sleep(0.1)
            assert ggs._reg.get(tid, "ramp_u2")["pct"] == p1   # 退出后不再爬
        finally:
            ggs._reg.finish(tid, "done", user_id="ramp_u2")

    def test_toc_scene_timeout_passthrough(self, monkeypatch):
        """场景超时表：资料目录提取带 TOC_LLM_TIMEOUT，其余场景保持默认 None。"""
        import config
        import llm_provider_factory as lpf
        from services import course_service as cs
        cap = []
        monkeypatch.setattr(lpf, "call_llm_for_user", lambda uid, prompt, context="",
                            scene="", timeout=None, thinking=None: cap.append(timeout) or "ok")
        cs._llm("p", scene="资料目录提取", uid="1")
        cs._llm("p", scene="课程结构生成", uid="1")
        assert cap[0] == config.TOC_LLM_TIMEOUT
        assert cap[0] > 300                      # 确实放宽于默认 300s
        assert cap[1] is None                    # 其余场景不碰默认

    def test_route_c_pct_rises_above_15(self, client, au, sync_convert, monkeypatch):
        """路线 C 实链：提取期间轮询到 pct 高于 15（缓爬生效，不像死机）。"""
        import config
        from services import course_service as cs
        from services import goal_gen_service as ggs
        from services import material_service as ms
        monkeypatch.setattr(config, "MATERIAL_INJECT_BUDGET", 10)
        monkeypatch.setattr(config, "TOC_LLM_TIMEOUT", 60)
        monkeypatch.setattr(ggs, "_RAMP_EVERY_S", 0.2)   # 缓爬周期提速，验收窗口内必动
        m = _upload(client, au, "爬料.txt", ("u" * 4000).encode("utf-8"))
        gate = threading.Event()

        def fake(prompt, scene="", uid=None):
            if scene == "资料目录提取":
                gate.wait(10)                    # 卡住提取片：让缓爬有时间生效
                return json.dumps({"items": [{"item": "条目", "anchor": "uuuu"}]})
            return _mods([(f"模块{i}", [(f"课{i}-{j}", [f"{m['id']}:1"])
                                       for j in range(1, 4)]) for i in range(3)])
        monkeypatch.setattr(cs, "_llm", fake)
        tid = _submit(client, au, {"subject_name": "__personal__",
                                   "goal_text": "爬坡验收", "material_ids": [m["id"]],
                                   "focus_mode": "strict"})
        deadline = time.time() + 8
        seen = []
        while time.time() < deadline:
            t = client.get(f"/api/course/goals/task/{tid}",
                           headers=_h(au)).get_json()["data"]["task"]
            seen.append(t.get("pct") or 0)
            if t["status"] in ("done", "error"):
                break
            if (t.get("stage") == "toc" and (t.get("pct") or 0) > 15):
                gate.set()
            time.sleep(0.05)
        gate.set()
        _poll(client, au, tid)
        assert max(seen) > 15, seen   # 15% 基线上确实动过

