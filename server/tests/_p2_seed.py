# -*- coding: utf-8 -*-
"""P2 CDP 断言数据准备：给桌面登录用户的'特征'知识点注入关联题目探针流水。

用法：python server/tests/_p2_seed.py seed|clean
数据全部带 P2CDP 前缀题干，clean 按前缀删除（先错题后流水），不碰真实数据。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import db_adapter  # noqa: E402
import config  # noqa: E402


def conn():
    return db_adapter.get_connection(str(config.DB_PATH))


def clean_one(c, uid):
    # psycopg2 参数化模式下 LIKE 通配 % 需转义为 %%
    c.execute(
        "DELETE FROM error_questions WHERE practice_record_id IN "
        "(SELECT id FROM practice_records WHERE user_id = ? AND question_content LIKE 'P2CDP%%')", (uid,))
    c.execute("DELETE FROM practice_records WHERE user_id = ? AND question_content LIKE 'P2CDP%%'", (uid,))


def clean():
    c = conn()
    try:
        uids = [r[0] for r in c.execute(
            "SELECT DISTINCT user_id FROM practice_records WHERE question_content LIKE 'P2CDP%%'").fetchall()]
        for uid in uids:
            clean_one(c, uid)
        c.commit()
        print('CLEANED', uids)
    finally:
        c.close()


def seed():
    c = conn()
    try:
        row = c.execute(
            "SELECT k.user_id, k.id, k.subject_name FROM knowledge_points k "
            "JOIN users u ON u.user_id = k.user_id "
            "WHERE k.point_name = '特征' ORDER BY k.id DESC LIMIT 1").fetchone()
        if not row:
            raise SystemExit('未找到 特征 知识点（登录用户）')
        uid, pid, subject = row[0], row[1], row[2]
        clean_one(c, uid)  # 幂等重跑
        cur = c.cursor()
        # 12 道非错题（答对 1 次）+ 3 道错题（答错入错题池，带正确答案/解析/熟练度）
        for i in range(12):
            cur.execute(
                "INSERT INTO practice_records (user_id, subject_name, knowledge_point_id, "
                "question_content, user_answer, is_correct, question_type, options_json, practice_time) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uid, subject, pid, f'P2CDP探针题对{i}：以下关于特征的说法，A.正确 B.错误，应选？',
                 'A', 1, 'single', '["说法一", "说法二", "说法三", "说法四"]',
                 f'2026-10-08 09:{i % 60:02d}:00'))
        err_recs = []
        for i in range(3):
            cur.execute(
                "INSERT INTO practice_records (user_id, subject_name, knowledge_point_id, "
                "question_content, user_answer, is_correct, question_type, options_json, practice_time) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uid, subject, pid, f'P2CDP探针题错{i}：特征的测量值是？A.实例属性 B.无关量 C.随机数 D.常量',
                 'B', 0, 'single', '["实例属性", "无关量", "随机数", "常量"]',
                 f'2026-10-08 10:{i % 60:02d}:00'))
            cur.execute("SELECT id FROM practice_records WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,))
            err_recs.append(cur.fetchone()[0])
        for j, rid in enumerate(err_recs):
            cur.execute(
                "INSERT INTO error_questions (user_id, subject_name, knowledge_point_id, "
                "practice_record_id, review_status, current_proficiency, correct_answer, explanation) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uid, subject, pid, rid, 0, 20 + j, 'A', f'P2CDP解析{j}：特征取实例属性'))
        c.commit()
        print(f'SEEDED uid={uid} pid={pid} subject={subject} ok=12 wrong=3')
    finally:
        c.close()


if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) > 1 else 'seed'
    seed() if mode == 'seed' else clean()
