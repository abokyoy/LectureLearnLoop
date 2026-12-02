# -*- coding: utf-8 -*-
"""复测 ely.cc.cd + e5b5 key（判 530 是否隧道瞬断；一次性诊断，直连）。"""
import json
import time
import requests

url = "https://ely.cc.cd/v1/chat/completions"
key = "sk-strata-e5b5202ef6cfb6dffd3eba5b46665ca77ccb754e61d17d35bfb155692dfa360c"
model = "qwen36-ud-q4_k_xl"
s = requests.Session()
s.trust_env = False  # 直连，排除本机代理因素
out = {}

for name, content, mx, tout in (
        ("chat", "1+1等于几？只回数字。", 16, 30),
        ("retry2", "只回两个字：连通", 16, 30),
        ("struct", "输出 JSON 对象 {\"modules\":[{\"title\":\"监督学习\","
                   "\"lessons\":[{\"title\":\"线性回归\"}]}]}，只输出 JSON。", 300, 120)):
    t0 = time.time()
    try:
        r = s.post(url, headers={"Authorization": "Bearer " + key}, timeout=tout, json={
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": mx,
            "chat_template_kwargs": {"enable_thinking": False}})
        out[name] = {"status": r.status_code, "sec": round(time.time() - t0, 1),
                     "head": r.text[:300]}
    except Exception as e:
        out[name] = {"error": repr(e)[:200], "sec": round(time.time() - t0, 1)}
    time.sleep(1.5)

with open("_ely_recheck_out.json", "w", encoding="utf-8") as f:
    f.write(json.dumps(out, ensure_ascii=False, indent=2))
print("DONE")
