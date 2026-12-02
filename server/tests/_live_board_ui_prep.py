# -*- coding: utf-8 -*-
"""UI 验证预置：注册固定测试用户 bsmui01 并注入 3 句课堂对话（供浏览器真机走查）。"""
import sys
import requests

BASE = "http://127.0.0.1:5057"
U, PW = "bsmui01", "pass1234"
sys.path.insert(0, ".")

r = requests.post(BASE + "/api/auth/register", json={"username": U, "password": PW}, timeout=30)
if r.status_code == 200:
    au = r.json()["data"]
else:  # 已注册过：改登录
    au = requests.post(BASE + "/api/auth/login", json={"username": U, "password": PW},
                       timeout=30).json()["data"]
from conftest import seed_balance
seed_balance(str(au["user_id"]), 500.0)
h = {"Authorization": "Bearer " + au["token"]}
for role, t in [("teacher", "今天讲二次函数的配方，先把 x^2 系数提出。"),
                ("student", "老师，为什么顶点式能直接看出最大值？"),
                ("teacher", "因为顶点纵坐标就是最值，开口向下取最大。")]:
    rr = requests.post(BASE + "/api/board/speech", json={"role": role, "text": t},
                       headers=h, timeout=30)
    assert rr.json().get("success"), rr.text
print("PREP_OK user=%s uid=%s" % (U, au["user_id"]))
