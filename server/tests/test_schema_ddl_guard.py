# -*- coding: utf-8 -*-
"""schema DDL 防死锁机制断言（2026-11-17 PG 死锁事故回归 + 评审修复护栏）。

事故链：init_postgres_schema 对已存在列仍执行 ALTER TABLE ... ADD COLUMN
IF NOT EXISTS（拿 AccessExclusive）+ 全量 DDL 攒在一个大事务里，且由 get_kms()
懒初始化在首批线上请求时触发，与跨 LLM 调用持有 course_lessons 行锁的业务
事务互等 → PostgreSQL 检测到死锁。

修复口径（database/schema_postgres.py）：
1) 列/索引已存在、NOT NULL 已放宽、重建对定义已到位 → 整条跳过（稳态零锁）；
2) 真正执行的 DDL 每次尝试前置 SET lock_timeout 快速失败 + 有界重试（仅锁类错误）
   ——修W1：池连接非 autocommit，rollback 抹掉事务内 SET，必须循环内重发；
3) 逐条提交即时放锁；
4) 结束 RESET lock_timeout 并立即提交——修W2：否则被 close 的 rollback 吃掉，
   脏会话参数随池连接回炉污染业务语句；
5) DROP+CREATE 重建对按指纹判定（修W3）：定义新版到位整对跳过（无空窗）；
   旧定义先 DROP 并同步快照，配套 CREATE 必执行。

运行方式（server/ 目录）：python -m pytest tests/test_schema_ddl_guard.py -v
纯桩连接单测，不依赖 PG。
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database.schema_postgres as sp  # noqa: E402

# 重建对新版定义指纹（与 sp._REBUILD_FINGERPRINT 对齐）：含 topic_token 即三轨版
_NEW_IDXDEF = ("CREATE UNIQUE INDEX uq_mcourse_inflight ON public.micro_courses "
               "USING btree (user_id, source_type, (CASE WHEN source_type = 'error' "
               "THEN ... 'error_ids' WHEN source_type = 'prep' THEN ... 'topic_token' "
               "ELSE ... 'anchor_kp_id' END)) WHERE (status = 'error'::text)")
_OLD_IDXDEF = ("CREATE UNIQUE INDEX uq_mcourse_inflight ON public.micro_courses "
               "USING btree (user_id, (source_ref)::jsonb->>'anchor_kp_id') "
               "WHERE (status = 'error'::text)")  # 2026-11-05 前的旧双轨版：无 topic_token


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        self._conn.statements.append(sql)
        s = sql.strip()
        if s.upper().startswith("SELECT TABLE_NAME"):
            self._conn.rows = [(t, c, "YES") for t, c in self._conn.cols]
        elif s.upper().startswith("SELECT INDEXNAME"):
            self._conn.rows = list(self._conn.idxs.items())
        else:
            self._conn.rows = []
            self._conn.maybe_fail(sql)

    def fetchall(self):
        return self._conn.rows

    def close(self):
        pass


class FakeConn:
    """桩连接：记录语句序列；支持「匹配子串的语句前 N 次抛指定错误」。"""

    def __init__(self, cols, idxs, fail_substr=None, fail_error="", fail_times=0):
        self.cols = cols          # [(table, column)]
        self.idxs = idxs          # {indexname: indexdef}
        self.statements: list[str] = []
        self.commits = 0
        self.last_commit_at = -1   # 最后一次 commit 发生时已发出的语句数（钉 RESET+commit 顺序）
        self.rollbacks = 0
        self.rows: list = []
        self._fail_substr = fail_substr
        self._fail_error = fail_error
        self._fail_left = fail_times

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self.last_commit_at = len(self.statements)

    def rollback(self):
        self.rollbacks += 1

    def maybe_fail(self, sql):
        if (self._fail_substr and self._fail_substr in sql and self._fail_left > 0):
            self._fail_left -= 1
            raise Exception(self._fail_error)


def _all_pairs():
    """按被测口径从 PG_TABLES 提取稳态全集：全部 (表,列)（含 DROP NOT NULL
    放宽列，视为已可空）与索引名→新版定义。"""
    cols = set()
    idxs = {}
    for ddl in sp.PG_TABLES:
        m = sp._RE_ALTER_COL.search(ddl)
        if m:
            cols.add((sp._tname(m.group(1)), sp._tname(m.group(2))))
        d = sp._RE_ALTER_DROPNN.search(ddl)
        if d:
            cols.add((sp._tname(d.group(1)), sp._tname(d.group(2))))
        c = sp._RE_CREATE_INDEX.search(ddl)
        if c:
            nm = sp._tname(c.group(1))
            idxs[nm] = _NEW_IDXDEF if nm == "uq_mcourse_inflight" else ("CREATE INDEX " + nm)
    return cols, idxs


def _executed_table_ddls(conn):
    return [s for s in conn.statements
            if re.match(r"^\s*(ALTER TABLE|CREATE (UNIQUE )?INDEX|DROP INDEX)", s, re.I)]


def _assert_reset_committed(conn):
    """二轮评审 Warning：RESET 必须是真的被 commit 落地（变异测试曾证明
    只断言 statements[-1]/commits>=1 拦不住删掉 finally 里 commit 的重构）。"""
    assert conn.statements[-1].startswith("RESET lock_timeout")
    assert conn.last_commit_at == len(conn.statements)


def test_steady_state_zero_lock_ddl():
    """稳态（列/索引全在、NOT NULL 已放宽、重建对定义新版）：零表级 DDL 执行。"""
    cols, idxs = _all_pairs()
    conn = FakeConn([(t, c) for t, c in cols], idxs)
    sp.init_postgres_schema(conn)
    assert _executed_table_ddls(conn) == []
    _assert_reset_committed(conn)


def test_missing_column_runs_ddl_with_lock_timeout_and_commit():
    """缺列时：该 ALTER 被执行，且前置 SET lock_timeout、逐条 commit 放锁。"""
    cols, idxs = _all_pairs()
    cols.discard(("course_lessons", "toc_refs"))
    conn = FakeConn([(t, c) for t, c in cols], idxs)
    sp.init_postgres_schema(conn)
    alters = [s for s in conn.statements
              if "toc_refs" in s and s.strip().upper().startswith("ALTER TABLE")]
    assert len(alters) == 1
    i = conn.statements.index(alters[0])
    assert conn.statements[i - 1].startswith("SET lock_timeout")
    assert conn.commits >= 1
    _assert_reset_committed(conn)


def test_notnull_already_relaxed_skipped():
    """DROP NOT NULL 已可空→跳过；不可空→照执行（新库建表后必须放宽）。"""
    cols, idxs = _all_pairs()
    cols.discard(("practice_records", "knowledge_point_id"))
    conn = FakeConn([(t, c) for t, c in cols], idxs)
    sp.init_postgres_schema(conn)
    hits = [s for s in conn.statements
            if "DROP NOT NULL" in s and "practice_records" in s]
    assert len(hits) == 1  # 缺这一对 → 只有它被执行，其余两条跳过
    assert len([s for s in conn.statements if "DROP NOT NULL" in s]) == 1


def test_rebuild_pair_fingerprint():
    """重建对三口径（修W3）：新版定义整对跳过；旧定义先删后建；无索引只建不删。"""
    cols, idxs = _all_pairs()
    # a) 定义已是新版 → DROP、CREATE 都不执行（稳态无空窗）
    conn = FakeConn([(t, c) for t, c in cols], dict(idxs))
    sp.init_postgres_schema(conn)
    assert not any("uq_mcourse_inflight" in s for s in _executed_table_ddls(conn))
    # b) 旧版定义（无 topic_token）→ DROP 紧跟 CREATE 重建
    idxs_old = dict(idxs)
    idxs_old["uq_mcourse_inflight"] = _OLD_IDXDEF
    conn2 = FakeConn([(t, c) for t, c in cols], idxs_old)
    sp.init_postgres_schema(conn2)
    pair = [s for s in conn2.statements if "uq_mcourse_inflight" in s
            and re.match(r"^\s*(DROP|CREATE)", s, re.I)]
    assert len(pair) == 2
    assert pair[0].upper().startswith("DROP INDEX")
    assert pair[1].upper().startswith("CREATE UNIQUE INDEX")
    # c) 索引不存在 → no-op DROP 跳过，CREATE 照跑
    idxs3 = {k: v for k, v in idxs.items() if k != "uq_mcourse_inflight"}
    conn3 = FakeConn([(t, c) for t, c in cols], idxs3)
    sp.init_postgres_schema(conn3)
    d3 = [s for s in conn3.statements if s.strip().upper().startswith("DROP INDEX")]
    assert d3 == []
    assert any("uq_mcourse_inflight" in s and s.strip().upper().startswith("CREATE")
               for s in conn3.statements)


def test_lock_timeout_error_retries_with_set_inside_loop(monkeypatch):
    """修W1：每次重试尝试前都必须重新前置 SET lock_timeout（rollback 会抹掉
    事务内的 SET，循环外发一次则第 2/3 次无限等锁裸奔）。"""
    sleeps: list = []
    monkeypatch.setattr(sp.time, "sleep", lambda s: sleeps.append(s))
    cols, idxs = _all_pairs()
    cols.discard(("notes", "content"))
    conn = FakeConn([(t, c) for t, c in cols], idxs,
                    fail_substr="ADD COLUMN IF NOT EXISTS content",
                    fail_error="canceling statement due to lock timeout",
                    fail_times=sp.DDL_RETRIES - 1)
    sp.init_postgres_schema(conn)  # 不抛
    assert len(sleeps) == sp.DDL_RETRIES - 1
    assert conn.rollbacks == sp.DDL_RETRIES - 1
    # 逐条核对：目标 ALTER 的每次执行前紧邻一条 SET
    for i, s in enumerate(conn.statements):
        if "ADD COLUMN IF NOT EXISTS content" in s:
            assert conn.statements[i - 1].startswith("SET lock_timeout")
            assert i >= 1


def test_retry_exhausted_raises(monkeypatch):
    """重试仍超时：有界放弃并上抛（启动期 fail-fast，好过拖成全库大锁）。"""
    monkeypatch.setattr(sp.time, "sleep", lambda s: None)
    cols, idxs = _all_pairs()
    cols.discard(("notes", "content"))
    conn = FakeConn([(t, c) for t, c in cols], idxs,
                    fail_substr="ADD COLUMN IF NOT EXISTS content",
                    fail_error="canceling statement due to lock timeout",
                    fail_times=sp.DDL_RETRIES)
    with pytest.raises(Exception, match="lock timeout"):
        sp.init_postgres_schema(conn)
    # 即使最终失败，RESET+提交也必须执行（连接归还池前清会话参数）
    _assert_reset_committed(conn)


def test_non_lock_error_fails_fast_no_retry():
    """非锁类错误（如语法）：立即上抛，不浪费重试。"""
    cols, idxs = _all_pairs()
    cols.discard(("notes", "content"))
    conn = FakeConn([(t, c) for t, c in cols], idxs,
                    fail_substr="ADD COLUMN IF NOT EXISTS content",
                    fail_error="syntax error at or near \"ALTER\"",
                    fail_times=99)
    with pytest.raises(Exception, match="syntax error"):
        sp.init_postgres_schema(conn)
    bad = [s for s in conn.statements if "ADD COLUMN IF NOT EXISTS content" in s]
    assert len(bad) == 1  # 只执行了一次，无重试
