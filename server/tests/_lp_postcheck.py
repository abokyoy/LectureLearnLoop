# -*- coding: utf-8 -*-
"""重启后功能断言：
1) 带 token 请求 GET /api/learning-path —— 新代码在“无知识点”时应返回 500+明确文案
   （旧代码返回 success:true,data:null，前端只能报笼统“学习路径生成失败”），以此指纹判定新代码已加载；
2) 直查 DB 确认真实用户(5b22ff93dcc5)的机器学习学习路径缓存行存在（用户点击将直接命中缓存渲染）。
"""
import json
import sys

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
import requests

s = requests.Session()
s.trust_env = False  # 忽略 V2RAYN 代理，直连 localhost（P048）
BASE = 'http://127.0.0.1:6001'

token = open(r'e:\LLM\LectureLearnLoop\server\logs\ui_walk_token.txt', encoding='utf-8').read().strip()
r = s.get(BASE + '/api/learning-path', params={'subject': '不存在学科_断言用'},
          headers={'Authorization': 'Bearer ' + token}, timeout=30)
body = r.text[:300]
print('HTTP', r.status_code, body)
# jsonify 默认 ensure_ascii=True，中文在原始文本里是 \uXXXX 转义，必须解析后再断言
err_msg = ''
try:
    err_msg = (r.json() or {}).get('error', '')
except Exception:
    pass
new_code = r.status_code == 500 and '学科无知识点' in err_msg
print('FINGERPRINT_NEW_CODE =', new_code)

sys.path.insert(0, r'e:\LLM\LectureLearnLoop\server')
from database import db_adapter

conn = db_adapter.get_connection()
cur = conn.cursor()
cur.execute("SELECT version, updated_time, length(path_data) FROM learning_paths WHERE user_id = ? AND subject_name = ?",
            ('5b22ff93dcc5', '机器学习'))
row = cur.fetchone()
conn.close()
print('REAL_USER_CACHE =', tuple(row) if row else None)
assert new_code and row, 'ASSERT FAILED'
print('RESULT: PASS')
