# -*- coding: utf-8 -*-
"""目标导向学习 真实 LLM 冒烟（Task 13）。

对 5010 测试实例跑真实全链路（烧真实积分，独立测试用户，不污染正式数据）：
注册 → 建目标（结构生成）→ tree → 前测出题/交卷（随机答案→大概率 full）→
后练出题/交卷 → extract 真实提取 → confirm 入库 → complete → tree 复核。
结果落盘 _cg_real_smoke_out.txt；token/goal/lid 落 _cg_real_state.json 供截图脚本用。
运行：python tests/_cg_real_smoke.py   （超时预估 25 min，单步打印耗时）
"""
import json
import time
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:5010"
OUT = Path(__file__).resolve().parent / "_cg_real_smoke_out.txt"
STATE = Path(__file__).resolve().parent / "_cg_real_state.json"

U = "cgs_" + uuid.uuid4().hex[:6]
PW = "pass1234"
SUBJ = "冒烟机器学习" + uuid.uuid4().hex[:4]
GOAL = "从零学习机器学习：理解监督/无监督学习、线性回归、梯度下降、过拟合与正则化，能独立完成简单建模"

_lines = []


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    _lines.append(line)
    OUT.write_text("\n".join(_lines), encoding="utf-8")  # 每步落盘，超时也不丢进度


def call(method, path, token=None, body=None, timeout=600):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode("utf-8"))
            code = r.status
    except urllib.error.HTTPError as e:
        j = json.loads(e.read().decode("utf-8", "replace"))
        code = e.code
    dt = time.time() - t0
    return code, j, dt


def main():
    log(f"SMOKE user={U} subject={SUBJ}")
    code, j, dt = call("POST", "/api/auth/register", body={"username": U, "password": PW})
    assert code == 200 and j.get("success"), (code, j)
    token = j["data"]["token"]
    log(f"register ok {dt:.1f}s")

    # 测试用户注资 50 积分（独立用户隔离，不碰正式数据；新用户初始余额为 0）
    import base64
    import sys as _s
    _s.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from database import db_adapter
    import config
    import credits_service as cr
    seg = token.split(".")[1]
    uid = str(json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))["uid"])
    cr.get_balance(uid)  # 懒建号（同六期微课测口径）
    conn = db_adapter.get_connection(str(config.DB_PATH))
    conn.execute("UPDATE user_credits SET balance = 50 WHERE user_id = ?", (uid,))
    conn.commit()
    bal = conn.execute("SELECT balance FROM user_credits WHERE user_id = ?", (uid,)).fetchone()
    conn.close()
    log(f"credits injected uid={uid} balance={bal[0] if bal else 'ROW-MISSING'}")

    # 1) 建目标：真实结构生成
    code, j, dt = call("POST", "/api/course/goals", token,
                       {"subject_name": SUBJ, "goal_text": GOAL})
    if code != 200 or not j.get("success"):
        log(f"GOAL FAIL {code} {json.dumps(j, ensure_ascii=False)[:500]}")
        return 1
    d = j["data"]
    gid = d["goal"]["id"]
    mods = d["modules"]
    lid = mods[0]["lessons"][0]["id"]
    n_les = sum(len(m["lessons"]) for m in mods)
    log(f"goal ok {dt:.1f}s modules={len(mods)} lessons={n_les} lid={lid}")
    for m in mods:
        log("  - " + m["title"] + " :: " + ", ".join(l["title"] for l in m["lessons"]))

    # 2) tree 复核
    code, j, dt = call("GET", f"/api/course/goals/{gid}/tree", token)
    assert code == 200, (code, j)
    log(f"tree ok {dt:.1f}s progress={j['data']['progress']}")

    # 3) 前测：出题 + 随机交卷（大概率部分错 → full 详解版）
    code, j, dt = call("GET", f"/api/course/lessons/{lid}/pretest", token)
    assert code == 200, (code, j)
    nq = len(j["data"]["questions"])
    log(f"pretest pack ok {dt:.1f}s n={nq}")
    code, j, dt = call("POST", f"/api/course/lessons/{lid}/pretest", token,
                      {"answers": [0] * nq})
    if code != 200:
        log(f"PRETEST SUBMIT {code} {json.dumps(j, ensure_ascii=False)[:400]}")
        return 1
    dd = j["data"]
    log(f"pretest submit ok {dt:.1f}s score={dd['score']} mode={dd['mode']} "
        f"lesson_status={dd['lesson']['status']} md_len={len(dd['lesson'].get('content_md') or '')}")

    # 4) 后练：出题 + 交卷 → learned
    code, j, dt = call("GET", f"/api/course/lessons/{lid}/postquiz", token)
    assert code == 200, (code, j)
    nq = len(j["data"]["questions"])
    log(f"postquiz pack ok {dt:.1f}s n={nq}")
    code, j, dt = call("POST", f"/api/course/lessons/{lid}/postquiz", token,
                      {"answers": [0] * nq})
    assert code == 200, (code, j)
    log(f"postquiz submit ok {dt:.1f}s score={j['data']['score']} status={j['data']['lesson_status']}")

    # 5) 真实提取知识点
    code, j, dt = call("POST", f"/api/course/lessons/{lid}/extract", token, {})
    if code != 200:
        log(f"EXTRACT {code} {json.dumps(j, ensure_ascii=False)[:400]}")
        confs = []
    else:
        pts = j["data"]["points"]
        log(f"extract ok {dt:.1f}s points={len(pts)}: "
            + " | ".join(p["name"] for p in pts[:8]))
        confs = [{"action": "new", "subject_name": SUBJ,
                  "point_data": {"point_name": p["name"], "core_description": p.get("description") or "",
                                 "category": p.get("category") or "", "importance": p.get("importance") or ""}}
                 for p in pts[:3]]

    # 6) 确认入库（前 3 个）
    if confs:
        code, j, dt = call("POST", "/api/knowledge/confirm", token, {"confirmations": confs})
        log(f"confirm {code} {dt:.1f}s saved={j.get('data', {}).get('saved_point_ids')} "
            f"{json.dumps(j, ensure_ascii=False)[:200] if not j.get('success') else ''}")

    # 7) complete + tree 复核
    code, j, dt = call("POST", f"/api/course/lessons/{lid}/complete", token, {})
    assert code == 200, (code, j)
    log(f"complete ok {dt:.1f}s {j['data']}")
    code, j, dt = call("GET", f"/api/course/goals/{gid}/tree", token)
    log(f"tree after progress={j['data']['progress']}")
    code, j, dt = call("GET", f"/api/course/goals/{gid}/attempts", token)
    rows = j["data"]["attempts"]
    log(f"attempts n={len(rows)} kinds={[r['kind'] for r in rows]}")

    STATE.write_text(json.dumps({"user": U, "token": token, "goal_id": gid, "lid": lid,
                                 "subject": SUBJ}, ensure_ascii=False), encoding="utf-8")
    log("SMOKE DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
