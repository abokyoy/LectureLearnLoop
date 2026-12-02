# -*- coding: utf-8 -*-
"""断言 _normalize_learning_path_prerequisites：非法引用过滤 + 强制破环（评审修复回归）"""
import sys
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, r'e:\LLM\LectureLearnLoop\server')
from config import load_config
from knowledge_management import MindmapManager, DatabaseManager

_cfg = load_config()
from config import DB_PATH
km = MindmapManager(DatabaseManager(str(DB_PATH)), _cfg)

def kp(nid, prereq):
    return {'id': nid, 'type': 'existing_kp', 'name': nid, 'prerequisites': prereq}

# case1: 双节点互环 A<->B，B 另引用不存在的 X、自引用、重复
data = {'nodes': [kp('A', ['B']), kp('B', ['A', 'X', 'B', 'kp_1']), kp('kp_1', []),
                  {'id': 'stage_1', 'type': 'stage'}]}
km._normalize_learning_path_prerequisites(data)
nmap = {n['id']: n['prerequisites'] for n in data['nodes'] if n.get('type') == 'existing_kp'}
assert nmap['B'] == ['kp_1'], nmap  # X/自引用/重复被清，环边按 DFS 回边只留一条方向
assert nmap['A'] == [] or nmap['B'] == ['kp_1'], nmap
# 破环后整图必须无环
def has_cycle(m):
    color = {k: 0 for k in m}
    def dfs(u):
        color[u] = 1
        for v in m.get(u, []):
            if color.get(v, 2) == 1:
                return True
            if color.get(v, 2) == 0 and dfs(v):
                return True
        color[u] = 2
        return False
    return any(color[k] == 0 and dfs(k) for k in m)
assert not has_cycle(nmap), nmap

# case2: 三节点环 A->B->C->A（按 id 排序 DFS，恰好断一条回边）
data2 = {'nodes': [kp('A', ['B']), kp('B', ['C']), kp('C', ['A'])]}
km._normalize_learning_path_prerequisites(data2)
n2 = {n['id']: n['prerequisites'] for n in data2['nodes']}
assert sum(len(v) for v in n2.values()) == 2, n2  # 3 条边断 1 条
assert not has_cycle(n2), n2

# case3: 无环图不动
data3 = {'nodes': [kp('A', []), kp('B', ['A']), kp('C', ['A', 'B'])]}
km._normalize_learning_path_prerequisites(data3)
n3 = {n['id']: n['prerequisites'] for n in data3['nodes']}
assert n3 == {'A': [], 'B': ['A'], 'C': ['A', 'B']}, n3

# case4: 非数组 prerequisites 置空
data4 = {'nodes': [kp('A', 'not-a-list'), {'id': 'B', 'type': 'supplement_kp', 'name': 'B'}]}
km._normalize_learning_path_prerequisites(data4)
assert data4['nodes'][0]['prerequisites'] == []
assert data4['nodes'][1]['prerequisites'] == []

print('RESULT: PASS')
