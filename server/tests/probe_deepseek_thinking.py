# -*- coding: utf-8 -*-
"""阶段0实弹探测（成本优化方案 2026-11-10）：deepseek-flash 关思考参数验证。

官方文档（api-docs.deepseek.com）口径：
- body 带 "thinking": {"type": "disabled"} 关思考；"enabled" 开；
- 两者都省略且无 reasoning_effort 时【默认开思考】——这就是账单输出 token
  远超返回正文（11-09 账单 60.3 万 vs 日志正文 ~4.7 万字）的根因。

本脚本用同一超小提示词打三个变体，把 usage 与 message 键名逐条落盘对比：
  plain     省略 thinking（默认开）→ 预期 completion_tokens 明显大
  off       thinking:disabled      → 预期 completion_tokens ≈ 正文 token
  on        thinking:enabled       → 与 plain 同量级（参数显式化验证）
判定：三请求都 200 且 off 的 completion_tokens 显著小于 plain → 参数生效。
非 200（402=欠费 / 400=参数不认识）也要把状态码与响应体落盘，供裁定。
零业务依赖：httpx 直连（trust_env=False，DeepSeek 国内直连，勿走 V2RAYN）。
"""
import json
import sys

sys.path.insert(0, r"e:\LLM\LectureLearnLoop\server")
import httpx
import config

OUT = r"e:\LLM\LectureLearnLoop\server\logs\_probe_thinking_result.json"
MSG = [{"role": "user", "content": "回答：1+1=? 只输出数字"}]

cfg = config.load_config()
url = cfg["deepseek_api_url"]
headers = {"Authorization": "Bearer " + cfg["deepseek_api_key"],
           "Content-Type": "application/json"}
model = cfg.get("deepseek_model", "deepseek-flash")

VARIANTS = {
    "plain": {},
    "off": {"thinking": {"type": "disabled"}},
    "on": {"thinking": {"type": "enabled"}},
}

results = {}
for name, extra in VARIANTS.items():
    body = {"model": model, "messages": MSG, "stream": False, "max_tokens": 64}
    body.update(extra)
    rec = {"request_extra": extra}
    try:
        r = httpx.post(url, headers=headers, json=body, timeout=60, trust_env=False)
        rec["status"] = r.status_code
        if r.status_code == 200:
            d = r.json()
            msg = (d.get("choices") or [{}])[0].get("message", {})
            rec["message_keys"] = sorted(msg.keys())
            rec["content"] = (msg.get("content") or "")[:80]
            rec["reasoning_len"] = len(msg.get("reasoning_content") or "")
            rec["usage"] = d.get("usage") or {}
        else:
            rec["error_body"] = r.text[:300]
    except Exception as e:  # noqa: BLE001
        rec["exception"] = f"{type(e).__name__}: {str(e)[:200]}"
    results[name] = rec

with open(OUT, "w", encoding="utf-8") as f:
    json.dump({"model": model, "results": results}, f, ensure_ascii=False, indent=2)

# 简报也打一行到 stdout（终端噪声时以文件为准）
try:
    u_off = results["off"].get("usage", {})
    u_plain = results["plain"].get("usage", {})
    print("PROBE DONE ->", OUT,
          "| plain completion:", u_plain.get("completion_tokens"),
          "| off completion:", u_off.get("completion_tokens"),
          "| status:", {k: results[k].get("status") for k in results})
except Exception as e:  # noqa: BLE001
    print("PROBE DONE ->", OUT, "| summary fail:", e)
