# -*- coding: utf-8 -*-
"""资料库 M1 断言测试（上传/去重/状态机/隔离/引用提示/转正丢弃/恢复）。

运行方式（server/ 目录）：python -m pytest tests/test_material_lib.py -v
转换全打桩（_convert_one 替身 + start_convert 同步化），不碰 Paddle 云端、不起线程。
测试数据用独立随机用户（注册即得 user_id），结束级联清理，禁止污染正式数据。
"""
import io
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

U = "mlb" + uuid.uuid4().hex[:8]
PW = "pass1234"
_MADE_MIDS = []   # 本模块创建的资料 id（teardown 清行清文件）
_MADE_GIDS = []   # 本模块创建的目标 id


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
    yield r.get_json()["data"]


@pytest.fixture(scope="module")
def au2x(client):
    r = client.post("/api/auth/register", json={"username": U + "x", "password": PW})
    assert r.status_code == 200
    yield r.get_json()["data"]


@pytest.fixture(scope="module", autouse=True)
def cleanup(au, au2x):
    yield
    ids = _MADE_MIDS or [0]
    gids = _MADE_GIDS or [0]
    ph = ",".join("?" * len(ids))
    gph = ",".join("?" * len(gids))
    conn = _conn()
    try:
        rows = conn.execute(f"SELECT file_path FROM materials WHERE id IN ({ph})",
                            tuple(ids)).fetchall()
        conn.execute(f"DELETE FROM goal_materials WHERE material_id IN ({ph})", tuple(ids))
        conn.execute(f"DELETE FROM materials WHERE id IN ({ph})", tuple(ids))
        conn.execute("DELETE FROM user_subjects WHERE user_id=?", (str(au["user_id"]),))
        conn.execute(f"DELETE FROM learning_goals WHERE id IN ({gph})", tuple(gids))
        conn.commit()
    finally:
        conn.close()
    for (fp,) in rows:
        try:
            Path(fp).unlink(missing_ok=True)
        except OSError:
            pass


def _h(au):
    return {"Authorization": "Bearer " + au["token"]}


@pytest.fixture()
def sync_convert(monkeypatch):
    """转换同步化：start_convert 直接执行替身转换并落 ready（免线程等待）。"""
    from services import material_service as ms

    def _fake_one(mid, uid, path, kind):
        return "转正文字内容" + path.read_text(encoding="utf-8")[:20]
    monkeypatch.setattr(ms, "_convert_one", _fake_one)

    def _sync(mid, user_id, path, kind):
        text = _fake_one(mid, user_id, path, kind)
        with _conn() as conn:
            conn.execute("UPDATE materials SET text_md=?, char_count=?, status='ready' "
                         "WHERE id=?", (text, len(text), mid))
            conn.commit()
    monkeypatch.setattr(ms, "start_convert", _sync)
    return ms


def _upload(client, au, name, data):
    r = client.post("/api/materials", data={"file": (io.BytesIO(data), name)},
                    headers=_h(au), content_type="multipart/form-data")
    if r.status_code == 200:
        _MADE_MIDS.append(r.get_json()["data"]["material"]["id"])
    return r


def test_upload_flow_txt(client, au, sync_convert):
    """txt 上传 → 即返 pending → 同步转换后 detail 为 ready 且 text_md 非空。"""
    r = _upload(client, au, "简历.txt", "我的技能: Python Flask".encode("utf-8"))
    assert r.status_code == 200, r.get_json()
    m = r.get_json()["data"]["material"]
    assert m["status"] == "pending" and m["kind"] == "txt"
    mm = client.get(f"/api/materials/{m['id']}", headers=_h(au)).get_json()["data"]["material"]
    assert mm["status"] == "ready" and mm["char_count"] > 0 and mm["text_md"]
    assert mm["ref_count"] == 0


def test_dedup(client, au, sync_convert):
    """同内容二次上传 → dedup=True，返回已有行不新建。"""
    data = "同一份内容去重测试".encode("utf-8")
    r1 = _upload(client, au, "a.txt", data)
    r2 = _upload(client, au, "b.txt", data)
    j2 = r2.get_json()["data"]
    assert j2["dedup"] is True
    assert j2["material"]["id"] == r1.get_json()["data"]["material"]["id"]


def test_bad_kind_rejected(client, au, sync_convert):
    r = _upload(client, au, "evil.exe", b"MZ\x90\x00")
    assert r.status_code == 400 and "类型" in r.get_json()["error"]


def test_empty_rejected(client, au, sync_convert):
    r = _upload(client, au, "空.txt", b"")
    assert r.status_code == 400


def test_convert_failure_and_retry(client, au, monkeypatch):
    """转换抛错 → failed+真实原因；retry → 重新走替身成功；非 failed retry → 409。"""
    from services import material_service as ms

    def boom(mid, uid, path, kind):
        raise ValueError("资料无有效文字内容（可能为空白文档）")
    monkeypatch.setattr(ms, "_convert_one", boom)
    monkeypatch.setattr(ms, "start_convert",
                        lambda mid, uid, path, kind: ms._convert_worker(mid, uid, path, kind))
    m = _upload(client, au, "坏文件.txt", b"xxx").get_json()["data"]["material"]
    mm = client.get(f"/api/materials/{m['id']}", headers=_h(au)).get_json()["data"]["material"]
    assert mm["status"] == "failed" and "空白" in mm["error"]

    def ok(mid, uid, path, kind):
        return "重试后的正常文字内容"
    monkeypatch.setattr(ms, "_convert_one", ok)
    rr = client.post(f"/api/materials/{m['id']}/retry", headers=_h(au))
    assert rr.status_code == 200
    assert rr.get_json()["data"]["material"]["status"] == "ready"
    rr2 = client.post(f"/api/materials/{m['id']}/retry", headers=_h(au))
    assert rr2.status_code == 409


def test_user_isolation(client, au, au2x, sync_convert):
    """B 用户不得读写 A 用户资料（404 语义），列表也不可见。"""
    m = _upload(client, au, "私有.txt", "私人简历内容".encode("utf-8")).get_json()["data"]["material"]
    hb = _h(au2x)
    assert client.get(f"/api/materials/{m['id']}", headers=hb).status_code == 404
    assert client.delete(f"/api/materials/{m['id']}", headers=hb).status_code == 404
    lst = client.get("/api/materials", headers=hb).get_json()["data"]["materials"]
    assert all(x["id"] != m["id"] for x in lst)


def test_delete_pending_rejected(client, au, monkeypatch):
    """pending 行删除 → 409（防 worker 孤儿写入）；ready 行可删、行必消失。"""
    from services import material_service as ms
    monkeypatch.setattr(ms, "start_convert", lambda *a, **k: None)  # 保持 pending
    m = _upload(client, au, "转换中.txt", b"busy").get_json()["data"]["material"]
    h = _h(au)
    assert client.delete(f"/api/materials/{m['id']}", headers=h).status_code == 409
    with _conn() as conn:
        conn.execute("UPDATE materials SET status='ready' WHERE id=?", (m["id"],))
        conn.commit()
    assert client.delete(f"/api/materials/{m['id']}", headers=h).status_code == 200
    assert client.get(f"/api/materials/{m['id']}", headers=h).status_code == 404
    _MADE_MIDS.remove(m["id"])


def test_reference_count_and_promote_discard(client, au, sync_convert):
    """goal_materials 关联后 ref_count>0；promote 改 source；discard 仅删 conv_temp。"""
    from services import material_service as ms
    m = _upload(client, au, "题库.txt", "党建原题".encode("utf-8")).get_json()["data"]["material"]
    uid = str(au["user_id"])
    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO learning_goals (user_id, subject_name, goal_text, status) "
                           "VALUES (?,?,'测试目标','ready')", (uid, "个人学习"))
        gid = cur.lastrowid
        _MADE_GIDS.append(gid)
        conn.execute("INSERT INTO goal_materials (goal_id, material_id) VALUES (?,?)", (gid, m["id"]))
        conn.commit()
    finally:
        conn.close()
    assert ms.reference_count(m["id"], uid) == 1
    mm = client.get(f"/api/materials/{m['id']}", headers=_h(au)).get_json()["data"]["material"]
    assert mm["ref_count"] == 1
    # conv_temp 行 discard → 删
    with _conn() as conn:
        conn.execute("UPDATE materials SET source='conv_temp' WHERE id=?", (m["id"],))
        conn.commit()
    ms.discard(m["id"], uid)
    assert ms.get_material(m["id"], uid) is None
    _MADE_MIDS.remove(m["id"])
    # upload 行 discard 无害（不删正式资料）
    m2 = _upload(client, au, "正式.txt", b"lib").get_json()["data"]["material"]
    ms.discard(m2["id"], uid)
    assert ms.get_material(m2["id"], uid)["source"] == "upload"


def test_recover_on_startup(monkeypatch):
    """遗留 pending 置 failed（重启恢复语义，文案含原因）。"""
    from services import material_service as ms
    uid = "recover_probe_" + uuid.uuid4().hex[:6]
    conn = _conn()
    try:
        conn.execute("INSERT INTO materials (user_id, title, kind, file_path, content_hash, status) "
                     "VALUES (?,'p','txt','x',?,'pending')", (uid, uuid.uuid4().hex))
        conn.commit()
    finally:
        conn.close()
    ms.recover_on_startup(lambda: _conn())
    conn = _conn()
    try:
        st = conn.execute("SELECT status, error FROM materials WHERE user_id=?", (uid,)).fetchone()
        conn.execute("DELETE FROM materials WHERE user_id=?", (uid,))
        conn.commit()
    finally:
        conn.close()
    assert st[0] == "failed" and "重启" in st[1]


def test_pdf_convert_delegates_to_hybrid(monkeypatch, tmp_path):
    """PDF 资料转换统一走 import_service.pdf_hybrid_convert 逐页零丢失公共函数
    （2026-11-17 用户裁定：不能遗漏任何一页的文字/图片；补认/合并逻辑本体
    的断言在 tests/test_pdf_ocr_gate_s3.py，此处只钉委托接线与任务标识）。"""
    from services import material_service as ms
    from services import import_service as imp
    pdf = tmp_path / "试卷.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    seen = {}

    def fake_hybrid(path, att, tid):
        seen["path"] = str(path)
        seen["att"] = str(att)
        seen["tid"] = tid
        return "试题页OCR补认内容。\n\n参考答案页文本层原文。" * 20

    monkeypatch.setattr(imp, "pdf_hybrid_convert", fake_hybrid)
    text = ms._convert_one(7, "u", pdf, "pdf")
    assert seen["tid"] == "material7"
    assert seen["att"].endswith("附件") and seen["path"].endswith("试卷.pdf")
    assert text.startswith("试题页OCR补认")
