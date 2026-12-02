# -*- coding: utf-8 -*-
"""P5 CDP 前置探针：确认 pid=1152 错题数据仍在（只读）"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import db_adapter  # noqa: E402
import config  # noqa: E402


def main():
    c = db_adapter.get_connection(str(config.DB_PATH))
    try:
        kp = c.execute(
            "SELECT point_name, subject_name, user_id FROM knowledge_points WHERE id = 1152").fetchone()
        print('kp 1152:', kp)
        if not kp:
            return
        uid = kp[2]
        rows = c.execute(
            "SELECT eq.id, eq.correct_answer, eq.current_proficiency, substr(pr.question_content,1,34) "
            "FROM error_questions eq JOIN practice_records pr ON eq.practice_record_id = pr.id "
            "WHERE eq.knowledge_point_id = 1152 AND eq.user_id = ? ORDER BY eq.id", (uid,)).fetchall()
        print('error rows under pid=1152 uid=%s: %d' % (uid, len(rows)))
        for r in rows:
            print(r)
    finally:
        c.close()


if __name__ == '__main__':
    main()
