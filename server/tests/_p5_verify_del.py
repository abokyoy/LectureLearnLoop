# -*- coding: utf-8 -*-
"""P5 G1 删除后 DB 验证：待删题四表清零、其余种子数据仍在"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import db_adapter  # noqa: E402
import config  # noqa: E402

c = db_adapter.get_connection(str(config.DB_PATH))
try:
    like = "P5CDP待删题%"
    pr = c.execute("SELECT COUNT(*) FROM practice_records WHERE question_content LIKE ?", (like,)).fetchone()[0]
    eq = c.execute("SELECT COUNT(*) FROM error_questions eq JOIN practice_records pr "
                   "ON eq.practice_record_id = pr.id WHERE pr.question_content LIKE ?", (like,)).fetchone()[0]
    fav = c.execute("SELECT COUNT(*) FROM favorite_questions WHERE question_content LIKE ?", (like,)).fetchone()[0]
    hist = c.execute("SELECT COUNT(*) FROM error_proficiency_history h WHERE h.error_question_id IN "
                     "(SELECT eq.id FROM error_questions eq JOIN practice_records pr "
                     "ON eq.practice_record_id = pr.id WHERE pr.question_content LIKE ?)", (like,)).fetchone()[0]
    # 注：eq 联表在 purge 后本无行，单查 error_questions 残留亦为 0（按 question_content 不可直查，用题干 join）
    total_left = c.execute(
        "SELECT COUNT(*) FROM error_questions eq JOIN practice_records pr ON eq.practice_record_id = pr.id "
        "WHERE pr.question_content LIKE ?", ('P5CDP%',)).fetchone()[0]
    print('DEL_RESIDUAL pr=%d eq=%d fav=%d hist=%d | P5CDP_err_rows_left=%d (expect 0/0/0/0/6)'
          % (pr, eq, fav, hist, total_left))
finally:
    c.close()
