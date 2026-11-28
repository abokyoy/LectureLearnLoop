# -*- coding: utf-8 -*-
"""报错诚实化白盒断言（2026-11-17 用户裁定：是什么错就报什么错，不要误报）。

背景实锤：系统 DeepSeek 槽位指向已死的 trycloudflare 隧道（HTTP 530），
界面却可能被笼统文案误导成代理/JSON 问题；DeepSeek 余额不足（402 /
Insufficient Balance）也必须直说「余额不足，请充值」。

覆盖 _extract_api_error / _friendly_api_error 两个公共函数：
- 上游 error.message / error.code / 顶层 message/msg / 字符串 error / 非 JSON 纯文本；
- 402+Insufficient Balance → 余额不足专文案且透传上游原文；
- 429 → 限流；GLM extra 语义（Coding Plan 速率/配额、Key 互不通用）；
- 530/origin → 节点不可达；
- 上游原文已在文案中时不重复拼接；
- GLMProvider HTTP 401 冒烟：走新链路后文案仍含「互不通用」（回归钉）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import llm_provider_factory as F


class _Resp:
    """伪造非 2xx 响应：payload 为 dict 走 json()，为 str 则 json() 抛错走 text。"""

    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = False
        self.text = payload if isinstance(payload, str) else ""

    def json(self):
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload


class ExtractApiErrorTest(unittest.TestCase):
    def test_01_error_message(self):
        r = _Resp({"error": {"message": "Insufficient Balance", "code": "1113"}})
        self.assertEqual(F._extract_api_error(r), "Insufficient Balance")

    def test_02_error_code_only(self):
        r = _Resp({"error": {"code": "429"}})
        self.assertEqual(F._extract_api_error(r), "429")

    def test_03_error_as_string(self):
        r = _Resp({"error": "invalid api key"})
        self.assertEqual(F._extract_api_error(r), "invalid api key")

    def test_04_top_level_message(self):
        r = _Resp({"message": "账号余额不足"})
        self.assertEqual(F._extract_api_error(r), "账号余额不足")

    def test_05_plain_text_body(self):
        r = _Resp("cloudflare tunnel error 530", status_code=530)
        self.assertEqual(F._extract_api_error(r), "cloudflare tunnel error 530")

    def test_06_truncate_200(self):
        r = _Resp({"error": {"message": "x" * 500}})
        self.assertEqual(len(F._extract_api_error(r)), 200)

    def test_07_empty_body(self):
        r = _Resp("")
        self.assertEqual(F._extract_api_error(r), "")

    def test_08_mask_secret_in_text(self):
        # 上游回显疑似密钥时必须掩码，防泄敏感信息
        r = _Resp("auth failed for sk-abcdef123456789")
        out = F._extract_api_error(r)
        self.assertNotIn("sk-abcdef123456789", out)
        self.assertIn("****", out)

    def test_09_mask_secret_in_json_message(self):
        r = _Resp({"error": {"message": "rejected token_ab12cd34ef56"}})
        out = F._extract_api_error(r)
        self.assertNotIn("token_ab12cd34ef56", out)
        self.assertIn("****", out)

    def test_10_mask_glm_hexdot_key_form(self):
        # 智谱 Key 真实形态 32hex.16hex（CodeReview Major#2）
        k = "f7a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6.1234567890abcdef"
        self.assertIn("****", F._mask_secret(f"key {k} rejected"))

    def test_11_html_body_flattened(self):
        # Cloudflare 死隧道 HTML 体：剥标签折叠空白，不得多行噪音直入 UI（Minor#4）
        r = _Resp("<!DOCTYPE html>\n<html><body><h1>Error 530</h1>\n"
                  "<p>origin not reachable</p></body></html>", status_code=530)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertNotIn("<", msg)
        self.assertIn("节点不可达", msg)


class FriendlyApiErrorTest(unittest.TestCase):
    def test_01_402_insufficient_balance(self):
        r = _Resp({"error": {"message": "Insufficient Balance"}}, status_code=402)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("余额不足，请充值", msg)
        self.assertIn("HTTP 402", msg)
        self.assertIn("Insufficient Balance", msg)  # 上游原文透传

    def test_02_balance_hint_without_402(self):
        # 状态码不规范（200 包 error 或 400）时靠特征词仍能识别余额问题
        r = _Resp({"error": {"message": "您的账户余额不足"}}, status_code=400)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("余额不足，请充值", msg)

    def test_03_429_rate_limit(self):
        r = _Resp({"error": {"message": "Rate limit reached"}}, status_code=429)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("调用频率/配额超限", msg)

    def test_04_glm_extra_semantics(self):
        r401 = _Resp({"error": {"message": "authentication failed"}}, status_code=401)
        msg = F._friendly_api_error("GLM", r401, extra={
            401: " - API Key无效（注意 Coding Plan Key 与标准 API Key 互不通用）"})
        self.assertIn("互不通用", msg)
        r429 = _Resp({"error": {"message": "quota exceeded"}}, status_code=429)
        msg2 = F._friendly_api_error("GLM", r429, extra={429: " - Coding Plan 速率/配额限制"})
        self.assertIn("Coding Plan 速率/配额限制", msg2)

    def test_05_530_origin_unreachable(self):
        r = _Resp("origin not reachable", status_code=530)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("节点不可达", msg)
        self.assertIn("HTTP 530", msg)

    def test_06_no_duplicate_detail(self):
        # 上游原文已完整出现在特化文案里时不再重复拼「上游返回」
        r = _Resp({"error": {"message": "模型账户余额不足，请充值后重试"}}, status_code=402)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertNotIn("上游返回", msg)

    def test_07_generic_error_passthrough(self):
        r = _Resp({"error": {"message": "internal server error"}}, status_code=500)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("HTTP 500", msg)
        self.assertIn("上游返回: internal server error", msg)

    def test_08_429_body_mentioning_api_key_stays_rate_limit(self):
        # CodeReview Major#1：文本启发式不得抢在显式状态码前把限流误报成 Key 无效
        r = _Resp({"error": {"message": "Rate limit reached for this API Key"}},
                  status_code=429)
        msg = F._friendly_api_error("GLM", r)
        self.assertIn("频率/配额超限", msg)
        self.assertNotIn("Key无效", msg)

    def test_09_402_body_mentioning_api_key_stays_balance(self):
        r = _Resp({"error": {"message": "Insufficient Balance for this API Key"}},
                  status_code=402)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("余额不足", msg)
        self.assertNotIn("Key无效", msg)

    def test_10_403_empty_body_keeps_dedicated_text(self):
        # CodeReview Minor#3：403 专文案不得回退成光秃秃状态码
        r = _Resp("", status_code=403)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("无权限或配额受限", msg)

    def test_11_522_maps_to_unreachable(self):
        # CodeReview Minor#5：CF 回源失败其他 520~530 同归节点不可达
        r = _Resp("", status_code=522)
        msg = F._friendly_api_error("DeepSeek", r)
        self.assertIn("节点不可达", msg)


class Glm401SmokeTest(unittest.TestCase):
    """GLMProvider 走新诚实链路的冒烟：401 报错必须含 Coding Plan 提示（回归钉）。"""

    def test_401_message_keeps_coding_plan_hint(self):
        import requests as _rq

        class _R401:
            status_code = 401
            ok = False
            text = '{"error": {"message": "invalid api key"}}'

            def json(self):
                import json as _j
                return _j.loads(self.text)

        prov = F.GLMProvider({"glm_api_key": "k", "glm_model": "m",
                              "glm_api_url": "https://example.invalid/v4"})
        orig = _rq.post
        try:
            _rq.post = lambda *a, **k: _R401()
            with self.assertRaises(Exception) as cm:
                prov.call("hi")
        finally:
            _rq.post = orig
        self.assertIn("互不通用", str(cm.exception))
        self.assertIn("HTTP 401", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
