# -*- coding: utf-8 -*-
"""P5 CDP 断言数据准备：给桌面登录用户的'特征'知识点(1152)注入错题池种子数据。

用法：python server/tests/_p5_seed.py seed|clean
数据全部用 P5CDP 前缀题干，clean 按前缀删除（历史→收藏→错题→流水），不碰真实数据。
设计（同题干去重后 6 题，熟练度升序）：
  QA prof10+90（同题干双行，验证去重）  QE prof15 缺正确答案（手动置灰/smart跳过）
  QB prof25（编辑靶题）  QC prof40  QD prof90（手动勾选靶题）  QDEL prof95（删除靶题，
  额外含同题干非错流水1条 + 熟练度历史2条 + 收藏1行，验证 purge 四表清零）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import db_adapter  # noqa: E402
import config  # noqa: E402

PREFIX = 'P5CDP'


def conn():
    return db_adapter.get_connection(str(config.DB_PATH))


def clean(c=None):
    own = c is None
    c = c or conn()
    try:
        c.execute(
            "DELETE FROM error_proficiency_history WHERE error_question_id IN "
            "(SELECT eq.id FROM error_questions eq JOIN practice_records pr ON eq.practice_record_id = pr.id "
            "WHERE pr.question_content LIKE ?)", (PREFIX + '%',))
        c.execute(
            "DELETE FROM favorite_questions WHERE question_content LIKE ?", (PREFIX + '%',))
        c.execute(
            "DELETE FROM error_questions WHERE practice_record_id IN "
            "(SELECT id FROM practice_records WHERE question_content LIKE ?)", (PREFIX + '%',))
        c.execute("DELETE FROM practice_records WHERE question_content LIKE ?", (PREFIX + '%',))
        c.commit()
        print('CLEANED')
    finally:
        if own:
            c.close()


def seed():
    c = conn()
    try:
        row = c.execute(
            "SELECT k.user_id, k.id, k.subject_name FROM knowledge_points k "
            "WHERE k.point_name = '特征' AND k.id = 1152").fetchone()
        if not row:
            raise SystemExit('未找到 特征(1152) 知识点')
        uid, pid, subject = row[0], row[1], row[2]
        clean(c)  # 幂等重跑
        cur = c.cursor()
        OPTS = '["实例属性", "无关量", "随机数", "常量"]'

        def rec(content, ans, ok, ts):
            cur.execute(
                "INSERT INTO practice_records (user_id, subject_name, knowledge_point_id, "
                "question_content, user_answer, is_correct, question_type, options_json, practice_time) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uid, subject, pid, content, ans, ok, 'single', OPTS, ts))
            cur.execute("SELECT id FROM practice_records WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,))
            return cur.fetchone()[0]

        def err(rid, prof, ca, expl):
            cur.execute(
                "INSERT INTO error_questions (user_id, subject_name, knowledge_point_id, "
                "practice_record_id, review_status, current_proficiency, correct_answer, explanation) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uid, subject, pid, rid, 0, prof, ca, expl))
            cur.execute("SELECT id FROM error_questions WHERE user_id = ? ORDER BY id DESC LIMIT 1", (uid,))
            return cur.fetchone()[0]

        qA = f'{PREFIX}题A：特征的测量值指什么？A.实例属性 B.无关量 C.随机数 D.常量'
        qB = f'{PREFIX}题B：多个特征共同组成什么？A.训练样本 B.标签 C.噪声 D.超参'
        qC = f'{PREFIX}题C：特征工程的主要目的是？A.提升模型表现 B.删数据 C.加大噪声 D.无用'
        qD = f'{PREFIX}题D：数值特征常见的预处理是？A.归一化 B.随机化 C.忽略 D.删除'
        qE = f'{PREFIX}题E：缺答案题特征的取值类型可以是？A.数值 B.类别 C.两者皆可 D.以上'
        qDel = f'{PREFIX}待删题：以下属于类别特征的是？A.颜色 B.身高 C.体重 D.温度'

        # QA 同题干双行（10/90），验证去重
        err(rec(qA, 'B', 0, '2026-10-07 09:00:00'), 10, 'A', f'{PREFIX}解析A')
        err(rec(qA, 'C', 0, '2026-10-07 09:01:00'), 90, 'A', f'{PREFIX}解析A')
        # QE 缺正确答案（prof 15）
        err(rec(qE, 'B', 0, '2026-10-07 09:02:00'), 15, '', '')
        # QB 编辑靶题（prof 25）
        err(rec(qB, 'B', 0, '2026-10-07 09:03:00'), 25, 'A', f'{PREFIX}解析B')
        # QC（prof 40）、QD 手动勾选靶题（prof 90）
        err(rec(qC, 'D', 0, '2026-10-07 09:04:00'), 40, 'A', f'{PREFIX}解析C')
        err(rec(qD, 'B', 0, '2026-10-07 09:05:00'), 90, 'A', f'{PREFIX}解析D')
        # QDEL 删除靶题（prof 95）：双错题行 + 同题干非错流水 + 历史2条 + 收藏1行
        e1 = err(rec(qDel, 'B', 0, '2026-10-07 09:06:00'), 95, 'A', f'{PREFIX}解析DEL')
        e2 = err(rec(qDel, 'C', 0, '2026-10-07 09:07:00'), 96, 'A', f'{PREFIX}解析DEL')
        rec(qDel, 'A', 1, '2026-10-07 09:08:00')  # 同题干答对流水，purge 应一并删
        cur.execute("INSERT INTO error_proficiency_history (error_question_id, proficiency, timestamp) "
                    "VALUES (?,?,?)", (e1, 50, '2026-10-07 10:00:00'))
        cur.execute("INSERT INTO error_proficiency_history (error_question_id, proficiency, timestamp) "
                    "VALUES (?,?,?)", (e2, 60, '2026-10-07 10:01:00'))
        cur.execute("INSERT INTO favorite_questions (user_id, subject_name, knowledge_point_id, "
                    "question_content, correct_answer) VALUES (?,?,?,?,?)",
                    (uid, subject, pid, qDel, 'A'))
        c.commit()
        print(f'SEEDED uid={uid} pid={pid} subject={subject} uniq=6 rows=8')
    finally:
        c.close()


if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) > 1 else 'seed'
    seed() if mode == 'seed' else clean()
