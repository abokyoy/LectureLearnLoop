# -*- coding: utf-8 -*-
"""目标生成测试公共助手（R10 异步契约，多测试文件共用，公共函数注册制）。"""
import time


def seed_balance(user_id, balance=1000.0):
    """测试用户充值（POST goals 受理即预检积分闸 §8，注册不发每日赠分，
    不播种余额会被受理层 402 拦截；与真实账号余额>0 同口径）。"""
    import credits_service as cr
    with cr._conn() as conn:
        cr.ensure_account(conn, str(user_id))
        conn.execute("UPDATE user_credits SET balance=? WHERE user_id=?",
                     (balance, str(user_id)))
        conn.commit()


def gen_goal(client, auth_header, payload, timeout=30.0):
    """POST /api/course/goals 受理后轮询任务至 done，返回终态 task dict
    （含 goal/modules/progress）。error 终态直接带原因抛断言。

    专测 error 路径（积分不足/LLM 非法）的断言不走本函数，
    参见 test_course_api.py::_gen（返回终态不 assert done）。
    """
    r = client.post("/api/course/goals", json=payload, headers=auth_header)
    assert r.status_code == 200, r.get_json()
    tid = r.get_json()["data"]["task_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = client.get(f"/api/course/goals/task/{tid}",
                       headers=auth_header).get_json()["data"]["task"]
        assert t["status"] != "error", t.get("error")
        if t["status"] == "done":
            return t
        time.sleep(0.05)
    raise AssertionError("goal-gen 任务超时未终态")
