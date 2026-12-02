# -*- coding: utf-8 -*-
"""擦黑板结课总结轮断言测试（2026-12-01 用户诉求：结课彻底清场 + 课堂总结落库）。

三块覆盖，LLM 全 monkeypatch（仿 test_course_notes 范式）：
1. 内存面：append_speech 惰性会话键；clear_board 轻擦保留会话/字幕（旧语义不回退）；
   hard_clear 彻底清场（字幕/舞台/课件键/会话键翻篇，outbox 与 assign 保留）；
2. 服务面：_parse/_transcript 容错；persist_line 幂等落库（真 PG 独立测试用户）；
   save_pending/save_result/save_error 三态；resolve_subject 回退；build_and_store
   全链（ready + 无课文 → 学科知识库「课堂总结」知识点，重复结课同条刷新）；
3. HTTP 面：/api/board/speech 逐句落库、/api/board/clear 结课返回 summary_key、
   /api/board/summary 三态查询与鉴权 401。
运行（server/ 目录）：python -m pytest tests/test_board_summary.py -v
"""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm_provider_factory as LP  # noqa: E402
from services import board_summary as BS  # noqa: E402
from services import lecture_board as LB  # noqa: E402

U = "bsm" + uuid.uuid4().hex[:8]
PW = "pass1234"
FAKE_UID = "bsm-mem-" + uuid.uuid4().hex[:6]   # 纯内存面用的假 uid（不入库）

LLM_OUT = ('```json\n{"outline": ["- 引入转置定义", "性质三条逐条推演", "例题演练"], '
           '"questions": [{"q": "转置的转置是本身吗", "a": "是，(Aᵀ)ᵀ=A"}, '
           '{"q": "", "a": "空问题应被过滤"}, {"q": "何时用转置", "a": "内积与二次型场景"}]}\n```')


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
    return r.get_json()["data"]


def _h(token):
    return {"Authorization": "Bearer " + token}


def _conn():
    from database import db_adapter
    import config
    return db_adapter.get_connection(str(config.DB_PATH))


@pytest.fixture(scope="module", autouse=True)
def _cleanup():
    yield
    conn = _conn()
    uids = [r[0] for r in conn.execute(
        "SELECT user_id FROM users WHERE username=?", (U,)).fetchall()] + [FAKE_UID]
    for sql in (
        "DELETE FROM board_speech WHERE user_id=?",
        "DELETE FROM board_summaries WHERE user_id=?",
        "DELETE FROM lesson_notes WHERE user_id=?",
        "DELETE FROM knowledge_points WHERE user_id=?",
    ):
        for uid in uids:
            conn.execute(sql, (uid,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 1. 内存面

def test_session_key_lazy_and_stable():
    line = LB.append_speech(FAKE_UID, "teacher", "同学们看这张板")
    assert line and line["id"] == 1
    k1 = LB.get_session_key(FAKE_UID)
    assert k1 and len(k1) == 16
    LB.append_speech(FAKE_UID, "student", "老师我没听懂")
    assert LB.get_session_key(FAKE_UID) == k1   # 同一堂课同一会话键


def test_clear_board_light_keeps_session_and_speech():
    k1 = LB.get_session_key(FAKE_UID)
    snap = LB.clear_board(FAKE_UID)             # 讲课中途轻擦：字幕与会话键都在
    assert LB.get_session_key(FAKE_UID) == k1
    assert len(snap.get("speech") or []) == 2


def test_hard_clear_wipes_but_keeps_outbox_and_assign():
    LB.set_assign(FAKE_UID, "text", "t1", "标签", raw_text="原文")
    k0 = LB.get_session_key(FAKE_UID)
    with LB._lock:
        b = LB._board(FAKE_UID)
        b["lesson_key"] = "ab12cd34ef56ab12"
        b["anim"] = {"mode": "playing"}
        b["outbox"] = [{"oid": 1, "lesson_key": "ab12cd34ef56ab12"}]
    snap = LB.hard_clear(FAKE_UID)
    assert snap.get("speech") == []                    # 字幕流清空（不再遗留上一堂课）
    assert snap.get("session_key_popped") == k0        # 会话键原子摘走（并发双擦只一人拿到）
    assert LB.get_session_key(FAKE_UID) is None        # 摘后板上已翻篇
    assert LB.get_lesson_key(FAKE_UID) is None         # 课件键翻篇，下堂课另起
    assert snap.get("anim") is None                    # 舞台收起
    assert len(snap.get("outbox") or []) == 1          # 待出 PNG 归档页保留
    assert LB.get_assign(FAKE_UID) is not None         # 指派保留（11-07 裁定口径）
    # 二次擦板摘不到键（Major-2 幂等防线）：不会重复起总结线程
    assert LB.hard_clear(FAKE_UID).get("session_key_popped") == ""


# ---------------------------------------------------------------- 2. 服务纯函数

def test_parse_tolerates_fence_and_junk():
    outline, qs = BS._parse(LLM_OUT)
    assert "转置定义" in outline and outline.startswith("- ")
    assert len(qs) == 2 and qs[0]["q"].startswith("转置")   # 空 q 被过滤


def test_parse_rejects_non_json():
    with pytest.raises(Exception):
        BS._parse("今天讲了转置，学生很满意。")


def test_transcript_tags_and_keeps_tail():
    convo = [{"role": "teacher", "text": "x" * 500}] * 60 + \
            [{"role": "student", "text": "最后一问"}]
    t = BS._transcript(convo)
    assert t.startswith("…（前文省略）")           # 超长保尾（讲课越后越关键）
    assert t.endswith("[学生] 最后一问")
    assert "[老师]" in t and len(t) <= BS._TRANSCRIPT_MAX + 40
    short = BS._transcript([{"role": "teacher", "text": "短句"}])
    assert short == "[老师] 短句"                  # 不超长不截断


# ---------------------------------------------------------------- 2b. 服务 + 真 PG

def test_persist_line_idempotent_and_load(au):
    uid, lk = str(au["user_id"]), "lk" + uuid.uuid4().hex[:12]
    BS.persist_line(uid, lk, 1, "teacher", "开始讲转置")
    BS.persist_line(uid, lk, 1, "teacher", "开始讲转置")   # 重复上报（seq 同）
    BS.persist_line(uid, lk, 2, "student", "转置的转置？")
    BS.persist_line(uid, lk, 3, "robot", "非法 role 拒收")
    BS.persist_line(uid, "", 4, "teacher", "无课键不落库")
    convo = BS.load_conversation(uid, lk)
    assert [(c["role"], c["text"]) for c in convo] == [
        ("teacher", "开始讲转置"), ("student", "转置的转置？")]
    conn = _conn()
    n = conn.execute("SELECT COUNT(*) FROM board_speech WHERE user_id=? AND lesson_key=''",
                     (uid,)).fetchone()[0]
    conn.close()
    assert n == 0   # 空键真没入库（Minor-4 拦截）


def test_summary_state_machine(au):
    uid, lk = str(au["user_id"]), "lk" + uuid.uuid4().hex[:12]
    BS.save_pending(uid, lk, None, "线性代数", "转置性质")
    s = BS.get_summary(uid, lk)
    assert s and s["status"] == "pending" and s["subject"] == "线性代数"
    BS.save_error(uid, lk, "LLM 超时")
    assert BS.get_summary(uid, lk)["status"] == "error"
    BS.save_pending(uid, lk, None, "线性代数", "转置性质")   # 重结覆盖回 pending
    assert BS.get_summary(uid, lk)["status"] == "pending"
    BS.save_result(uid, lk, "- 提纲一条", [{"q": "问", "a": "答"}])
    s = BS.get_summary(uid, lk)
    assert s["status"] == "ready" and s["questions"][0]["q"] == "问"


def test_resolve_subject_fallback(au):
    assert BS.resolve_subject(str(au["user_id"]), 999999999, 999999999) == "通用"


def test_build_and_store_free_lesson_knowledge_point(au, monkeypatch):
    """无课文（自由/错题课）→ 总结挂该学科知识库，标「… · 课堂总结」（用户裁定 A）；
    同课重结刷新同一条不重建。"""
    uid, lk = str(au["user_id"]), "lk" + uuid.uuid4().hex[:12]
    monkeypatch.setattr(LP, "call_llm_for_user", lambda *a, **k: LLM_OUT)
    convo = [{"role": "teacher", "text": "今天讲转置"}, {"role": "student", "text": "转置的转置？"}]
    BS.save_pending(uid, lk, None, "测试学科BSM", "转置性质")
    BS.build_and_store(uid, lk, convo, None, "测试学科BSM", "转置性质")
    assert BS.get_summary(uid, lk)["status"] == "ready"

    def _kps():
        conn = _conn()
        rows = conn.execute(
            "SELECT point_name, core_description FROM knowledge_points "
            "WHERE user_id=? AND subject_name=?", (uid, "测试学科BSM")).fetchall()
        conn.close()
        return rows
    rows = _kps()
    assert len(rows) == 1 and rows[0][0] == "转置性质 · 课堂总结"
    assert "转置的转置" in rows[0][1] and "提纲" not in rows[0][1][:1]
    # 重结：同一条被刷新，不是第二条
    BS.build_and_store(uid, lk, convo, None, "测试学科BSM", "转置性质")
    assert len(_kps()) == 1


def test_build_and_store_empty_conversation(au):
    uid, lk = str(au["user_id"]), "lk" + uuid.uuid4().hex[:12]
    BS.save_pending(uid, lk, None, "通用", "")
    BS.build_and_store(uid, lk, [], None, "通用", "")   # 无对话不烧 LLM，直接 ready
    assert BS.get_summary(uid, lk)["status"] == "ready"


# ---------------------------------------------------------------- 3. HTTP 面

def test_speech_http_persists(client, au):
    LB.hard_clear(str(au["user_id"]))          # 干净开堂
    r = client.post("/api/board/speech", json={"role": "teacher", "text": "上课第一句"},
                    headers=_h(au["token"]))
    assert r.get_json()["success"], r.get_json()
    lk = LB.get_session_key(str(au["user_id"]))
    assert lk and BS.load_conversation(str(au["user_id"]), lk)[0]["text"] == "上课第一句"


def test_clear_http_summary_and_get(client, au, monkeypatch):
    uid = str(au["user_id"])
    monkeypatch.setattr(LP, "call_llm_for_user", lambda *a, **k: LLM_OUT)
    client.post("/api/board/speech", json={"role": "student", "text": "什么是转置"},
                headers=_h(au["token"]))
    lk = LB.get_session_key(uid)
    r = client.post("/api/board/clear", headers=_h(au["token"]))
    d = r.get_json()["data"]
    assert d.get("speech") == [] and d.get("summary_key") == lk
    g = client.get("/api/board/summary?lesson_key=" + lk, headers=_h(au["token"]))
    s = g.get_json()["data"]
    assert s["status"] in ("pending", "ready")
    for _ in range(100):                       # 等后台线程收尾（monkeypatch 秒回）
        import time
        time.sleep(0.05)
        s = client.get("/api/board/summary?lesson_key=" + lk,
                       headers=_h(au["token"])).get_json()["data"]
        if s["status"] != "pending":
            break
    assert s["status"] == "ready" and s["questions"]
    assert LB.get_session_key(uid) is None     # 结课翻篇，下堂课新会话
    assert client.get("/api/board/summary", headers=_h(au["token"])
                      ).get_json()["success"] is False


def test_summary_requires_auth(client):
    assert client.get("/api/board/summary?lesson_key=x").status_code in (401, 403)
