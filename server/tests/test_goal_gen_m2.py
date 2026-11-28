# -*- coding: utf-8 -*-
"""M2 断言：带资料目标生成统一异步链（goal_gen_service + POST goals 新契约）。

设计权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md §9
覆盖：参数校验归一 / 三档契约与全塞 prompt 装配 / 任务终态与阶段 / 临时附件
promote-discard（R2）/ __personal__ 保护（R3/R7）/ 计费 uid / 任务越权 /
课程树资料徽章（§8）/ delete_goal 级联 goal_materials。
运行方式（server/ 目录）：python -m pytest tests/test_goal_gen_m2.py -v
LLM 与转换全打桩，不烧积分不碰 Paddle；独立随机测试用户，teardown 级联清理。
"""
import io
import json
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

U = "mg2" + uuid.uuid4().hex[:8]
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


@pytest.fixture(scope="module")
def au2x(client):
    r = client.post("/api/auth/register", json={"username": U + "x", "password": PW})
    assert r.status_code == 200
    yield r.get_json()["data"]


@pytest.fixture(scope="module", autouse=True)
def cleanup(au, au2x):
    yield
    conn = _conn()
    paths = [r[0] for r in conn.execute(
        "SELECT file_path FROM materials WHERE user_id=?", (str(au["user_id"]),)).fetchall()]
    for uid in (str(au["user_id"]), str(au2x["user_id"])):
        conn.execute("DELETE FROM goal_materials WHERE goal_id IN "
                     "(SELECT id FROM learning_goals WHERE user_id=?)", (uid,))
        conn.execute("DELETE FROM course_lessons WHERE module_id IN "
                     "(SELECT m.id FROM course_modules m JOIN learning_goals g ON m.goal_id=g.id "
                     "WHERE g.user_id=?)", (uid,))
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
    """转换同步化替身（同 M1 测试口径）：txt/md 直接给可断言文字并置 ready。"""
    from services import material_service as ms

    def _fake_one(mid, uid, path, kind):
        return "【转换正文】" + path.read_text(encoding="utf-8")[:30]
    monkeypatch.setattr(ms, "_convert_one", _fake_one)

    def _sync(mid, user_id, path, kind):
        text = _fake_one(mid, user_id, path, kind)
        with _conn() as conn:
            conn.execute("UPDATE materials SET text_md=?, char_count=?, status='ready' "
                         "WHERE id=?", (text, len(text), mid))
            conn.commit()
    monkeypatch.setattr(ms, "start_convert", _sync)


def _upload(client, au, name, data, source=None):
    form = {"file": (io.BytesIO(data), name)}
    if source:
        form["source"] = source
    r = client.post("/api/materials", data=form, headers=_h(au),
                    content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()
    m = r.get_json()["data"]["material"]
    _MIDS.append(m["id"])
    return m


def _mods_json():
    # 体量对齐 M2 最短链用例的 10h 约束（M3 起 sum(est) ±HOURS_TOL 硬校验生效）：
    # 4 模块 × 6 课 × 30min = 720min ∈ [390, 810]（±35%，2026-11-17 裁定）
    return json.dumps({"modules": [{"title": f"模块{i}", "description": "d",
                                    "lessons": [{"title": f"课文{i}-{j}", "description": "d",
                                                 "est_minutes": 30} for j in range(6)]}
                                   for i in range(4)]}, ensure_ascii=False)


@pytest.fixture()
def good_llm(monkeypatch):
    """打桩 cs._llm：cap 记录 (scene, prompt, uid)，返回合法课程结构。"""
    from services import course_service as cs
    cap = []

    def fake(prompt, scene="", uid=None):
        cap.append((scene, prompt, uid))
        return _mods_json()
    monkeypatch.setattr(cs, "_llm", fake)
    return cap


def _submit(client, au, payload):
    r = client.post("/api/course/goals", json=payload, headers=_h(au))
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["task_id"]


def _poll(client, au, task_id, timeout=30.0):
    """轮询到终态返回 task dict（done/error 均返回，供正反向断言）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = client.get(f"/api/course/goals/task/{task_id}",
                       headers=_h(au)).get_json()["data"]["task"]
        if t["status"] in ("done", "error"):
            return t
        time.sleep(0.05)
    raise AssertionError("任务超时未终态")


# ---------------------------------------------------------------- 参数校验

class TestValidateParams:
    def test_short_goal_rejected(self, client, au):
        from services import goal_gen_service as gs
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]), {"subject_name": "x", "goal_text": "短"})

    def test_bad_focus_and_hours(self, client, au):
        from services import goal_gen_service as gs
        base = {"subject_name": "x", "goal_text": "至少四个字的目标"}
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]), {**base, "focus_mode": "loose"})
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]), {**base, "study_minutes": 999999})
        # 分钟自由输入的新边界（2026-11-24）：超上限、低于最小档位都拒
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]), {**base, "study_minutes": 10})

    def test_course_kind_rules(self, client, au):
        """形态规则（2026-11-24 裁定）：<60 分自动归单节；system+<60 拒；
        single 无时长拒；single 超 480 拒；非法值拒。"""
        from services import goal_gen_service as gs
        base = {"subject_name": "x", "goal_text": "至少四个字的目标"}
        p = gs.validate_params(str(au["user_id"]), {**base, "study_minutes": 30})
        assert p["course_kind"] == "single" and p["study_minutes"] == 30
        p = gs.validate_params(str(au["user_id"]), {**base, "study_minutes": 120})
        assert p["course_kind"] == ""                    # 未选形态且 ≥60 → 体系化
        p = gs.validate_params(str(au["user_id"]),
                               {**base, "study_minutes": 120, "course_kind": "single"})
        assert p["course_kind"] == "single"
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]),
                               {**base, "study_minutes": 30, "course_kind": "system"})
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]), {**base, "course_kind": "single"})
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]),
                               {**base, "study_minutes": 600, "course_kind": "single"})
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]),
                               {**base, "study_minutes": 120, "course_kind": "duo"})

    def test_legacy_study_hours_compat(self, client, au):
        """老入参 study_hours（小时）兼容：折算为分钟存 study_minutes。"""
        from services import goal_gen_service as gs
        p = gs.validate_params(str(au["user_id"]),
                               {"subject_name": "x", "goal_text": "至少四个字的目标",
                                "study_hours": 10})
        assert p["study_minutes"] == 600 and p["course_kind"] == ""

    def test_mode_cleared_without_materials(self, client, au):
        """无资料 → 档位强制空，行为回一期（§5.2）。"""
        from services import goal_gen_service as gs
        p = gs.validate_params(str(au["user_id"]),
                               {"subject_name": "x", "goal_text": "至少四个字的目标",
                                "focus_mode": "strict"})
        assert p["focus_mode"] == "" and p["material_ids"] == []

    def test_personal_subject_display(self, client, au):
        """哨兵不得进提示词：subject_disp 换成「个人学习」（R3）。"""
        from services import goal_gen_service as gs
        p = gs.validate_params(str(au["user_id"]),
                               {"subject_name": "__personal__", "goal_text": "换个好工作要面试"})
        assert p["subject_disp"] == "个人学习"

    def test_not_ready_material_rejected(self, client, au, monkeypatch):
        from services import goal_gen_service as gs
        from services import material_service as ms
        monkeypatch.setattr(ms, "start_convert", lambda *a, **k: None)  # 保持 pending
        m = _upload(client, au, "还在转.txt", b"busy")
        with pytest.raises(ValueError):
            gs.validate_params(str(au["user_id"]),
                               {"subject_name": "x", "goal_text": "选未就绪资料的目标",
                                "material_ids": [m["id"]], "focus_mode": "strict"})

    def test_foreign_material_rejected(self, client, au, au2x, sync_convert):
        from services import goal_gen_service as gs
        m = _upload(client, au, "他人资料.txt", "私有内容".encode("utf-8"))
        with pytest.raises(ValueError):
            gs.validate_params(str(au2x["user_id"]),
                               {"subject_name": "x", "goal_text": "偷用别人资料不行",
                                "material_ids": [m["id"]], "focus_mode": "strict"})


# ---------------------------------------------------------------- prompt 装配

class TestPromptAssembly:
    def test_no_material_zero_regression(self):
        """无资料三参数全空：prompt 不含资料块/时长块（一期逐字节口径）。"""
        from services.course_service import _build_structure_prompt
        p = _build_structure_prompt("目标", "学科", ["kp1"])
        assert "学习资料" not in p and "总时长约束" not in p and "严格档" not in p

    def test_three_contracts_material_hours(self):
        from services.course_service import _build_structure_prompt, FOCUS_CONTRACT
        p = _build_structure_prompt("目标", "学科", [], material_text="原文ABC",
                                    focus_mode="strict", study_minutes=600)
        assert "----- 资料开始 -----" in p and "原文ABC" in p
        assert FOCUS_CONTRACT["strict"] in p
        assert "600 分钟" in p and "390~810" in p   # R6 ±35%（分钟口径）指令先行
        for mode, key in (("point", "以点带面"), ("extend", "拓展档")):
            q = _build_structure_prompt("目标", "学科", [], material_text="x", focus_mode=mode)
            assert key in q


# ---------------------------------------------------------------- 最短链（简历→面试课）

class TestMaterialGoalChain:
    def test_full_chain_promote_and_columns(self, client, au, sync_convert, good_llm):
        """正式资料 @ + conv_temp 附件 + strict + 10h：done 后转正、列落库、prompt 全塞。"""
        from services import material_service as ms
        m1 = _upload(client, au, "简历.txt", "我的技能: Python Flask 项目管理".encode("utf-8"))
        # 素材名避开「试题」二字：exam 强制配对路线（R11 规则①）对标题含"试题"的
        # 资料一律转路线 C（"面试题库"即含"试题"）；本用例业务意图是无资料域
        # 最短链全塞，与题目型无关，命名用"面试经验"保持 route A 口径。
        m2 = _upload(client, au, "面试经验.txt", "反问环节怎么问".encode("utf-8"),
                     source="conv_temp")
        assert ms.get_material(m2["id"], str(au["user_id"]))["source"] == "conv_temp"
        tid = _submit(client, au, {
            "subject_name": "__personal__", "goal_text": "三个月内拿后端offer",
            "study_minutes": 600, "focus_mode": "strict",
            "material_ids": [m1["id"]], "temp_uploads": [m2["id"]]})
        t = _poll(client, au, tid)
        assert t["status"] == "done", t
        gid = t["goal"]["id"]
        _GIDS.append(gid)
        assert (t["goal"]["study_minutes"] == 600 and t["goal"]["focus_mode"] == "strict"
                and t["goal"]["course_kind"] == "")
        assert t["pct"] == 100 and t["stage"] == "done"
        # prompt 全塞装配 + 后台线程显式 uid 计费（微课 S-1 口径）
        scene, prompt, uid = good_llm[0]
        assert scene == "生成课程结构" and uid == str(au["user_id"])
        assert "【简历】" in prompt and "【面试经验】" in prompt   # 双资料标题（stem）
        assert "【转换正文】反问环节怎么问" in prompt                    # 附件正文进 prompt
        assert "严格档" in prompt and "个人学习" in prompt              # 契约 + 哨兵不露出
        assert "__personal__" not in prompt
        # 附件已转正、goal_materials 双关联
        assert ms.get_material(m2["id"], str(au["user_id"]))["source"] == "upload"
        with _conn() as conn:
            n = conn.execute("SELECT COUNT(1) FROM goal_materials WHERE goal_id=?",
                             (gid,)).fetchone()[0]
        assert n == 2
        # 个人学习不建学科档（R3）
        with _conn() as conn:
            n = conn.execute("SELECT COUNT(1) FROM user_subjects WHERE user_id=? "
                             "AND subject_name='__personal__'", (str(au["user_id"]),)).fetchone()[0]
        assert n == 0
        # 课程树带资料徽章
        tree = client.get(f"/api/course/goals/{gid}/tree", headers=_h(au)).get_json()["data"]
        titles = {x["title"] for x in tree["materials"]}
        assert titles == {"简历", "面试经验"}
        # R7：个人学习目标课文禁提取入库（先造 content_md 绕过前置校验）
        lid = tree["modules"][0]["lessons"][0]["id"]
        with _conn() as conn:
            conn.execute("UPDATE course_lessons SET content_md=? WHERE id=?", ("# 正文" * 100, lid))
            conn.commit()
        r = client.post(f"/api/course/lessons/{lid}/extract", json={}, headers=_h(au))
        assert r.status_code == 400 and "个人学习" in r.get_json()["error"]
        type(self).GID = gid

    def test_material_deleted_badge(self, client, au, GID):
        """资料删除后关联悬置：树徽章显示「资料已删除」（§8）。"""
        with _conn() as conn:
            mid = conn.execute("SELECT material_id FROM goal_materials WHERE goal_id=? LIMIT 1",
                               (GID,)).fetchone()[0]
            conn.execute("UPDATE materials SET status='ready' WHERE id=?", (mid,))
            conn.commit()
        r = client.delete(f"/api/materials/{mid}", headers=_h(au))
        assert r.status_code == 200, r.get_json()
        tree = client.get(f"/api/course/goals/{GID}/tree", headers=_h(au)).get_json()["data"]
        assert any(x["title"] == "资料已删除" and x["status"] == "deleted"
                   for x in tree["materials"])

    def test_delete_goal_clears_links(self, client, au, GID):
        r = client.delete(f"/api/course/goals/{GID}", headers=_h(au))
        assert r.get_json()["success"], r.get_json()
        with _conn() as conn:
            assert conn.execute("SELECT COUNT(1) FROM goal_materials WHERE goal_id=?",
                                (GID,)).fetchone()[0] == 0


@pytest.fixture()
def GID(client, au):
    gid = getattr(TestMaterialGoalChain, "GID", None)
    assert gid, "前置链测试未产出目标"
    return gid


# ---------------------------------------------------------------- 失败路径

class TestFailurePaths:
    def test_llm_garbage_discards_temp_only(self, client, au, sync_convert, monkeypatch):
        """生成失败：临时附件 discard（行+文件删），正式资料不动，不落脏 goal。"""
        from services import course_service as cs
        from services import material_service as ms
        m1 = _upload(client, au, "留着.txt", "正式资料别删".encode("utf-8"))
        m2 = _upload(client, au, "扔掉.txt", "附件失败即弃".encode("utf-8"), source="conv_temp")
        monkeypatch.setattr(cs, "_llm", lambda prompt, scene="", uid=None: "垃圾输出")
        before = _goal_count(au)
        tid = _submit(client, au, {
            "subject_name": "失败链学科", "goal_text": "生成必然失败的目标链",
            "material_ids": [m1["id"]], "temp_uploads": [m2["id"]], "focus_mode": "point"})
        t = _poll(client, au, tid)
        assert t["status"] == "error" and t["error"]
        assert ms.get_material(m1["id"], str(au["user_id"])) is not None
        assert ms.get_material(m2["id"], str(au["user_id"])) is None
        assert _goal_count(au) == before

    def test_credits_error_flag(self, client, au, sync_convert, monkeypatch):
        import credits_service as cr
        from services import course_service as cs

        def boom(prompt, scene="", uid=None):
            raise cr.InsufficientCreditsError(balance=1)
        monkeypatch.setattr(cs, "_llm", boom)
        m = _upload(client, au, "临时弃.txt", "积分不足也要弃".encode("utf-8"),
                    source="conv_temp")
        tid = _submit(client, au, {
            "subject_name": "失败链学科", "goal_text": "积分不足的生成目标链",
            "temp_uploads": [m["id"]], "focus_mode": "strict"})
        t = _poll(client, au, tid)
        assert t["status"] == "error"
        assert t["credits_insufficient"] is True and t["credit_balance"] == 1
        # 失败一律弃附件（R2）：conv_temp 行连同文件删除，不留垃圾
        from services import material_service as ms
        assert ms.get_material(m["id"], str(au["user_id"])) is None
        _MIDS.remove(m["id"])


def _goal_count(au):
    with _conn() as conn:
        return conn.execute("SELECT COUNT(1) FROM learning_goals WHERE user_id=?",
                            (str(au["user_id"]),)).fetchone()[0]


# ---------------------------------------------------------------- 越权

class TestTaskIsolation:
    def test_cross_user_task_404(self, client, au, au2x, good_llm):
        tid = _submit(client, au, {"subject_name": "隔离学科", "goal_text": "任务越权隔离断言"})
        r = client.get(f"/api/course/goals/task/{tid}", headers=_h(au2x))
        assert r.status_code == 404
        # 收尾：等本人任务终态，防悬挂线程污染后续清理
        t = _poll(client, au, tid)
        assert t["status"] == "done"
        _GIDS.append(t["goal"]["id"])

    def test_no_materials_one_period_behavior(self, client, au, good_llm):
        """不带资料 = 一期行为：无契约无时长块，study_minutes=0 也照常受理。"""
        tid = _submit(client, au, {"subject_name": "老功能学科", "goal_text": "不带资料的旧目标"})
        t = _poll(client, au, tid)
        assert t["status"] == "done", t
        _GIDS.append(t["goal"]["id"])
        _, prompt, uid = good_llm[0]
        assert "学习资料" not in prompt and "总时长约束" not in prompt
        assert uid == str(au["user_id"])   # 统一异步后老路径同样显式计费
        assert t["goal"]["study_minutes"] == 0 and t["goal"]["focus_mode"] == ""


# ---------------------------------------------------------------- 单节课端到端

class TestSingleLessonChain:
    def test_small_minutes_auto_single_e2e(self, client, au, monkeypatch):
        """2026-11-24 新规则端到端：30 分钟不传形态 → 自动归 single，
        提示词走单节课口径（1~1 模块），课程树恰为 1 模块连讲课。"""
        import json as _json
        from services import course_service as cs
        cap = []

        def fake(prompt, scene="", uid=None):
            cap.append(prompt)
            # 30 min ∈ _minutes_bounds(30)=[19,40]（±35%），单模块单课合法结构
            # 课文名带「（第1节）」后缀：与模块名不同题（validate 全局查重）
            return _json.dumps({"modules": [{"title": "单节主题", "description": "d",
                                             "lessons": [{"title": "单节主题（第1节）", "description": "d",
                                                          "est_minutes": 30}]}]},
                               ensure_ascii=False)
        monkeypatch.setattr(cs, "_llm", fake)
        tid = _submit(client, au, {"subject_name": "单节学科", "goal_text": "只要一堂三十分钟的课",
                                   "study_minutes": 30})
        t = _poll(client, au, tid)
        assert t["status"] == "done", t
        _GIDS.append(t["goal"]["id"])
        assert t["goal"]["course_kind"] == "single" and t["goal"]["study_minutes"] == 30
        assert "单节课要求" in cap[0] and "1~1 个" in cap[0]   # 提示词与校验同口径（评审修R1）
        tree = client.get(f"/api/course/goals/{t['goal']['id']}/tree", headers=_h(au)).get_json()["data"]
        assert len(tree["modules"]) == 1 and len(tree["modules"][0]["lessons"]) == 1
