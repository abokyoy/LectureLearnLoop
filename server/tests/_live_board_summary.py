# -*- coding: utf-8 -*-
"""真机 API 链验证（擦黑板结课轮 2026-12-01）：对运行中的 5057 实例走完整用户流程。

注册测试用户 → 播种积分 → 上报3句课堂对话 → 查 state 字幕 → 结课擦板拿 summary_key
→ 轮询总结到终态 → 核对 board_speech 落库数与知识库「课堂总结」知识点。
真实 LLM（call_llm_for_user 计费链），结果落文件供 Read 读取。
"""
import sys
import time
import uuid

import requests

BASE = "http://127.0.0.1:5057"
U = "bsmlive" + uuid.uuid4().hex[:6]
PW = "pass1234"
out = []


def log(x):
    out.append(str(x))
    print(x)


sys.path.insert(0, ".")


def main():
    r = requests.post(BASE + "/api/auth/register", json={"username": U, "password": PW}, timeout=30)
    assert r.status_code == 200, r.text
    au = r.json()["data"]
    uid, tok = str(au["user_id"]), au["token"]
    from conftest import seed_balance
    seed_balance(uid, 500.0)
    h = {"Authorization": "Bearer " + tok}

    # 1) 课堂对话逐句上报（真实字幕链入口，等同 EXE 虚拟小智）
    lines = [("teacher", "今天我们讲矩阵的转置，定义是行列互换。"),
             ("student", "老师，转置的转置还是本身吗？"),
             ("teacher", "是的，(A的转置)的转置等于A，这是性质一。")]
    for role, t in lines:
        rr = requests.post(BASE + "/api/board/speech", json={"role": role, "text": t},
                           headers=h, timeout=30)
        assert rr.json().get("success"), rr.text
    st = requests.get(BASE + "/api/board/state", headers=h, timeout=30).json()["data"]
    log("state_speech_count=%d lesson_key=%s" % (len(st.get("speech") or []), st.get("lesson_key")))

    # 2) 结课擦板：应彻底清场并返回 summary_key
    rc = requests.post(BASE + "/api/board/clear", headers=h, timeout=60).json()
    assert rc.get("success"), rc
    d = rc["data"]
    lk = d.get("summary_key")
    log("clear speech=%d anim=%s lesson_key=%s summary_key=%s"
        % (len(d.get("speech") or []), d.get("anim"), d.get("lesson_key"), lk))
    assert lk, "结课未返回总结键"

    # 3) 轮询总结到终态（真实 LLM，最长 180s）
    deadline = time.time() + 180
    s = None
    while time.time() < deadline:
        time.sleep(3)
        g = requests.get(BASE + "/api/board/summary", params={"lesson_key": lk},
                         headers=h, timeout=30).json()
        if g.get("success"):
            s = g["data"]
            if s["status"] != "pending":
                break
    log("final_status=%s" % (s or {}).get("status"))
    log("outline=%s" % (s or {}).get("outline_md"))
    log("questions=%s" % (s or {}).get("questions"))
    log("error_note=%s" % (s or {}).get("error_note"))

    # 4) 库内侧写：board_speech 应有 3 行；知识库应出现「自由课 · 课堂总结」知识点
    from database import db_adapter
    import config
    conn = db_adapter.get_connection(str(config.DB_PATH))
    n = conn.execute("SELECT COUNT(*) FROM board_speech WHERE user_id=? AND lesson_key=?",
                     (uid, lk)).fetchone()[0]
    kps = conn.execute(
        "SELECT point_name, subject_name, LEFT(core_description, 80) FROM knowledge_points "
        "WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    notes = conn.execute("SELECT COUNT(*) FROM lesson_notes WHERE user_id=?", (uid,)).fetchone()[0]
    conn.commit(); conn.close()
    log("db board_speech rows=%d lesson_notes=%d" % (n, notes))
    for k in kps:
        log("kp: %s | %s | %s" % k)
    log("RESULT=" + ("OK" if n == 3 and (s or {}).get("status") == "ready" else "CHECK"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        log("FAIL " + traceback.format_exc())
    with open("tests/_live_board_result.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(out))
