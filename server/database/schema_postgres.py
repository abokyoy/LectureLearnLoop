# -*- coding: utf-8 -*-
"""PostgreSQL 全量表结构（与 SQLite 现存 schema 逐列对齐）。

设计决策：
1. 时间列统一用 TEXT，默认值 to_char(UTC now)——与 SQLite 历史存储格式
   （CURRENT_TIMESTAMP 为 UTC 'YYYY-MM-DD HH:MM:SS'）逐字节兼容，
   存量数据可直接拷贝，读取后 JSON 序列化行为不变；
2. 不建 FOREIGN KEY 约束：SQLite 默认未启用外键（PRAGMA foreign_keys 未开），
   业务从未依赖其强制；PG 建 FK 反而会阻断含孤儿行的存量迁移，保持语义一致；
3. UNIQUE 约束完整保留：INSERT OR IGNORE（→ ON CONFLICT DO NOTHING）依赖它们；
4. practice_* 四表新增 user_id 列：替代旧"每用户一个 sqlite 文件"的隔离方式，
   隔离收敛到列级（配套索引）；practice_id 的唯一性从全局改为按用户。
"""

import re
import time

# 主库 12 表（users + 11 业务表）+ practice 4 表，按依赖顺序执行
PG_TABLES = [
    # 用户
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_users_lower_username ON users (lower(username))",

    # 学科
    """
    CREATE TABLE IF NOT EXISTS user_subjects (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, subject_name)
    )
    """,

    # 知识点
    """
    CREATE TABLE IF NOT EXISTS knowledge_points (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        point_name TEXT NOT NULL,
        core_description TEXT NOT NULL,
        mastery_score INTEGER DEFAULT 50,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kp_user_subject ON knowledge_points (user_id, subject_name)",

    # 练习记录
    """
    CREATE TABLE IF NOT EXISTS practice_records (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        knowledge_point_id BIGINT NOT NULL,
        question_content TEXT NOT NULL,
        user_answer TEXT NOT NULL,
        is_correct INTEGER NOT NULL,
        question_type TEXT DEFAULT '',
        options_json TEXT,
        practice_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pr_user ON practice_records (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_pr_kp ON practice_records (knowledge_point_id)",
    # 存量库幂等补列（错题翻卡：选择题选项需随流水留存，否则复习时无选项可看）
    "ALTER TABLE practice_records ADD COLUMN IF NOT EXISTS question_type TEXT DEFAULT ''",
    "ALTER TABLE practice_records ADD COLUMN IF NOT EXISTS options_json TEXT",

    # 错题
    """
    CREATE TABLE IF NOT EXISTS error_questions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        knowledge_point_id BIGINT NOT NULL,
        practice_record_id BIGINT NOT NULL,
        review_status INTEGER DEFAULT 0,
        current_proficiency INTEGER DEFAULT 20,
        correct_answer TEXT DEFAULT NULL,
        explanation TEXT DEFAULT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_eq_user ON error_questions (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_eq_kp ON error_questions (knowledge_point_id)",

    # 笔记登记（二期：正文入库，MD 文件与库双向同步，库为轮询权威源）
    """
    CREATE TABLE IF NOT EXISTS notes (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        note_uuid TEXT NOT NULL UNIQUE,
        file_name TEXT NOT NULL,
        file_path TEXT NOT NULL,
        title TEXT,
        content_hash TEXT,
        content TEXT,
        recording INTEGER DEFAULT 0,
        word_count INTEGER DEFAULT 0,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_notes_user_path ON notes (user_id, file_path)",
    # 存量库幂等补列（二期新增）
    "ALTER TABLE notes ADD COLUMN IF NOT EXISTS content TEXT",
    "ALTER TABLE notes ADD COLUMN IF NOT EXISTS recording INTEGER DEFAULT 0",
    "ALTER TABLE notes ADD COLUMN IF NOT EXISTS word_count INTEGER DEFAULT 0",
    "CREATE INDEX IF NOT EXISTS idx_notes_recording ON notes (user_id, recording)",

    # ---- 练/记记忆内核（FSRS-5，2026-09-28 集成线回归）：状态列+星值，全部可空、旧代码前向兼容 ----
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS difficulty_score NUMERIC(3,1) DEFAULT 5.0",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS importance_score NUMERIC(3,1) DEFAULT 5.0",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS fsrs_stability DOUBLE PRECISION",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS fsrs_difficulty DOUBLE PRECISION",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS fsrs_state INTEGER DEFAULT 0",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS fsrs_reps INTEGER DEFAULT 0",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS fsrs_lapses INTEGER DEFAULT 0",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS last_review_time TEXT",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS due_time TEXT",
    "ALTER TABLE knowledge_points ADD COLUMN IF NOT EXISTS mastery_manual INTEGER DEFAULT 0",

    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS difficulty_score NUMERIC(3,1) DEFAULT 5.0",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS importance_score NUMERIC(3,1) DEFAULT 5.0",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS fsrs_stability DOUBLE PRECISION",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS fsrs_difficulty DOUBLE PRECISION",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS fsrs_state INTEGER DEFAULT 0",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS fsrs_reps INTEGER DEFAULT 0",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS fsrs_lapses INTEGER DEFAULT 0",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS last_review_time TEXT",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS due_time TEXT",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS mastery_manual INTEGER DEFAULT 0",

    # ---- 独立错题（手动录入，2026-10-12）：知识点绑定放宽为可空 + 来源标记 ----
    # 影子练习记录架构：手动错题也写 practice_records（题干存那里），kp 置 NULL 表示不依附知识点
    "ALTER TABLE practice_records ALTER COLUMN knowledge_point_id DROP NOT NULL",
    "ALTER TABLE error_questions ALTER COLUMN knowledge_point_id DROP NOT NULL",
    "ALTER TABLE error_questions ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'practice'",

    # ---- 错题学习单元升级（2026-10-14）：重练/举一反三流水挂回来源错题 + 薄弱点分析报告 ----
    # error_question_id：练这道错题的历史（每错题一份，类似知识点学习历史）；
    # 举一反三新题携带 root_error_id 语义同列（新题行存于派生题自己的流水上）
    "ALTER TABLE practice_records ADD COLUMN IF NOT EXISTS error_question_id BIGINT",
    "CREATE INDEX IF NOT EXISTS idx_pr_error ON practice_records (error_question_id)",
    """
    CREATE TABLE IF NOT EXISTS weakness_reports (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'global',
        error_ids TEXT,
        report_md TEXT NOT NULL,
        mindmap_json TEXT,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wr_user_subject ON weakness_reports (user_id, subject_name)",

    # 知识点熟练度历史（FSRS 曲线，与错题 error_proficiency_history 对称）
    """
    CREATE TABLE IF NOT EXISTS kp_proficiency_history (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        knowledge_point_id BIGINT NOT NULL,
        timestamp TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        mastery INTEGER NOT NULL,
        retrievability DOUBLE PRECISION
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kph_kp_time ON kp_proficiency_history (knowledge_point_id, timestamp)",

    # 记忆库卡片（用户标注入池；正/反面为标注时快照）
    """
    CREATE TABLE IF NOT EXISTS memory_cards (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        card_type TEXT NOT NULL,
        ref_id BIGINT NOT NULL,
        subject_name TEXT NOT NULL,
        front_text TEXT NOT NULL,
        back_text TEXT NOT NULL,
        added_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, card_type, ref_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mc_user_type ON memory_cards (user_id, card_type, subject_name)",

    # 知识点来源
    """
    CREATE TABLE IF NOT EXISTS knowledge_point_sources (
        id BIGSERIAL PRIMARY KEY,
        knowledge_point_id BIGINT NOT NULL,
        note_id BIGINT NOT NULL,
        extraction_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        note_uuid TEXT,
        UNIQUE(knowledge_point_id, note_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kps_note_uuid ON knowledge_point_sources (note_uuid)",

    # 错题熟练度历史
    """
    CREATE TABLE IF NOT EXISTS error_proficiency_history (
        id BIGSERIAL PRIMARY KEY,
        error_question_id BIGINT NOT NULL,
        timestamp TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        proficiency INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_eph_eq ON error_proficiency_history (error_question_id)",

    # 收藏题目
    """
    CREATE TABLE IF NOT EXISTS favorite_questions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        knowledge_point_id BIGINT NOT NULL,
        question_content TEXT NOT NULL,
        correct_answer TEXT DEFAULT NULL,
        explanation TEXT DEFAULT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fq_user ON favorite_questions (user_id)",
    # 解绑后的错题允许转收藏（无知识点归属），收藏表同步放宽——必须在建表之后（fresh install 时 ALTER 不存在表会整体 abort）
    "ALTER TABLE favorite_questions ALTER COLUMN knowledge_point_id DROP NOT NULL",

    # 知识脑图
    """
    CREATE TABLE IF NOT EXISTS knowledge_mindmaps (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        mindmap_data TEXT NOT NULL,
        version INTEGER DEFAULT 1,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, subject_name)
    )
    """,

    # 学习路径
    """
    CREATE TABLE IF NOT EXISTS learning_paths (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        path_data TEXT NOT NULL,
        version INTEGER DEFAULT 1,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, subject_name)
    )
    """,

    # ---- 练习历史四表（PracticeService；user_id 列化隔离）----
    """
    CREATE TABLE IF NOT EXISTS practice_sessions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        practice_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        selected_text TEXT,
        questions TEXT,
        user_answers TEXT,
        evaluation_result TEXT,
        answer_history TEXT,
        status TEXT DEFAULT 'created',
        created_at TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, practice_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ps_user_updated ON practice_sessions (user_id, updated_at DESC)",

    """
    CREATE TABLE IF NOT EXISTS practice_submissions (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        practice_id TEXT NOT NULL,
        submission_content TEXT,
        submission_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_psub_user ON practice_submissions (user_id, practice_id)",

    """
    CREATE TABLE IF NOT EXISTS practice_evaluations (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        practice_id TEXT NOT NULL,
        evaluation_content TEXT,
        score DOUBLE PRECISION,
        evaluation_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pev_user ON practice_evaluations (user_id, practice_id)",

    """
    CREATE TABLE IF NOT EXISTS practice_statistics (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        practice_id TEXT NOT NULL,
        total_questions INTEGER DEFAULT 0,
        correct_answers INTEGER DEFAULT 0,
        completion_time DOUBLE PRECISION DEFAULT 0,
        created_at TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pst_user ON practice_statistics (user_id, practice_id)",

    # ---- 微课生成（S1 知识点→微课，2026-10-30；一表一课/一表一页，逐页增量落库）----
    """
    CREATE TABLE IF NOT EXISTS micro_courses (
        id BIGSERIAL PRIMARY KEY,
        course_key TEXT NOT NULL UNIQUE,              -- 请求线程生成（后台线程按 key 定位，免回读自增 id 竞态）
        user_id TEXT NOT NULL,
        subject_name TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        source_type TEXT NOT NULL DEFAULT 'kp',      -- 一期仅 kp（薄弱点驱动），留位不建其它适配器
        source_ref TEXT NOT NULL DEFAULT '',          -- JSON：{kp_ids:[], error_ids:[], weakness_name, report_id}
        outline_json TEXT NOT NULL DEFAULT '',        -- 校验后的大纲 JSON
        status TEXT NOT NULL DEFAULT 'generating',    -- generating | ready | partial | failed
        error_note TEXT,                              -- 整课级失败原因（大纲失败留痕，评审 R1-7）
        version INTEGER DEFAULT 1,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mcourse_user ON micro_courses (user_id, updated_time DESC)",
    # 幂等增量列（既有约定，评审 R2-4）：已按旧版建表的库重跑 DDL 时补列
    "ALTER TABLE micro_courses ADD COLUMN IF NOT EXISTS error_note TEXT",
    # 黑板两段式轮（2026-11-05）：课堂归档课（source_type='live'）导出的 PDF/PPTX 相对路径
    "ALTER TABLE micro_courses ADD COLUMN IF NOT EXISTS export_rel TEXT",
    # 在飞唯一索引（评审 R1-5）：同一用户同一锚定只允许一节 generating 课，
    # 并发 create 由 INSERT 冲突拦截，杜绝 TOCTOU 双开双扣分。
    # 六期改造：错题深度讲解课（source_type='error'）按 error_ids 去重、知识点课按 anchor_kp_id，
    # 两轨互不劫持（旧版仅按 anchor_kp_id，同 kp 的错题课会与知识点课互撞）；
    # 黑板两段式轮（2026-11-05）再加 prep 轨（自写主题备课，无 anchor_kp_id）按 topic_token 去重，
    # 否则该列取 NULL 在唯一索引里不参与判重，同主题可双开双扣分；
    # DROP+CREATE 幂等：新库直接新版，旧库重跑迁移
    "DROP INDEX IF EXISTS uq_mcourse_inflight",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_mcourse_inflight ON micro_courses "
    "(user_id, source_type, (CASE WHEN source_type = 'error' "
    "THEN (source_ref)::jsonb->>'error_ids' "
    "WHEN source_type = 'prep' "
    "THEN (source_ref)::jsonb->>'topic_token' "
    "ELSE (source_ref)::jsonb->>'anchor_kp_id' END)) WHERE status = 'generating'",

    """
    CREATE TABLE IF NOT EXISTS micro_scenes (
        id BIGSERIAL PRIMARY KEY,
        course_id BIGINT NOT NULL,
        seq INTEGER NOT NULL,                         -- 页序（1 起）
        scene_type TEXT NOT NULL,                     -- explain | example | quiz | summary | interactive
        kp_id BIGINT,                                 -- 归属知识点（quiz 页必填，判分入池靠它）
        title TEXT NOT NULL DEFAULT '',
        content_json TEXT NOT NULL DEFAULT '',        -- 页型契约 JSON（quiz/interactive 为对象，其余含 narration）
        status TEXT NOT NULL DEFAULT 'pending',       -- pending | generating | done | failed | standby（七期：互动页占位待用户翻开生成）
        error_note TEXT,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(course_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mscene_course ON micro_scenes (course_id, seq)",

    # ---- 课堂对话落库 + 结课总结（擦黑板结课轮 2026-12-01，用户诉求）----
    # 黑板内存刻意不落库（临时草稿），但完整上课对话是「结课总结」的唯一原料，
    # 必须在 /api/board/speech 侧持久化（进程重启/长课超出 400 条滚动缓冲也不丢）。
    # lesson_key=本课键（未起课为空串行，结课按当前键取料）。seq 与内存 speech id 对齐。
    """
    CREATE TABLE IF NOT EXISTS board_speech (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        lesson_key TEXT NOT NULL DEFAULT '',
        seq BIGINT NOT NULL,                          -- 内存字幕发号（同 uid 单课内单调）
        role TEXT NOT NULL,                           -- teacher | student
        text TEXT NOT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_bspeech_lesson ON board_speech (user_id, lesson_key, seq)",
    # 结课总结：一次擦黑板结课产一条（同 lesson_key 重结覆盖），后台线程写回。
    # course_lesson_id 可空（目标导向课=课文笔记落点；自由/错题课=学科知识库）。
    """
    CREATE TABLE IF NOT EXISTS board_summaries (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        lesson_key TEXT NOT NULL,
        course_lesson_id BIGINT,
        subject_name TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        outline_md TEXT NOT NULL DEFAULT '',          -- 本课提纲（按教学脉络分条）
        questions_json TEXT NOT NULL DEFAULT '[]',    -- 学生问题+讲解要点整理 [{q,a}]
        status TEXT NOT NULL DEFAULT 'pending',       -- pending | ready | error
        error_note TEXT,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_bsummary_lesson ON board_summaries (user_id, lesson_key)",

    # ---- 目标导向学习（体系化课程，2026-11-11；设计 docs/superpowers/specs/2026-11-11-goal-driven-learning-design.md）----
    """
    CREATE TABLE IF NOT EXISTS learning_goals (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        subject_name TEXT NOT NULL,
        goal_text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',          -- draft|ready（生成成功=ready）
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cgoal_user_subject ON learning_goals (user_id, subject_name)",

    """
    CREATE TABLE IF NOT EXISTS course_modules (
        id BIGSERIAL PRIMARY KEY,
        goal_id BIGINT NOT NULL,
        ord INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cmodule_goal ON course_modules (goal_id)",

    """
    CREATE TABLE IF NOT EXISTS course_lessons (
        id BIGSERIAL PRIMARY KEY,
        module_id BIGINT NOT NULL,
        ord INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        est_minutes INTEGER NOT NULL DEFAULT 30,
        status TEXT NOT NULL DEFAULT 'new',            -- new|pretested|content_ready|learned|done
        content_md TEXT,
        content_mode TEXT,                             -- full|concise（前测分判定）
        pretest_score REAL,
        regen_count INTEGER NOT NULL DEFAULT 0,
        done_time TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_clesson_module ON course_lessons (module_id)",

    """
    CREATE TABLE IF NOT EXISTS course_tests (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL,                            -- pretest|postquiz|moduleexam
        lesson_id BIGINT,
        module_id BIGINT,
        questions_json TEXT NOT NULL,
        generated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ctest_lesson ON course_tests (lesson_id, kind)",
    "CREATE INDEX IF NOT EXISTS idx_ctest_module ON course_tests (module_id, kind)",

    """
    CREATE TABLE IF NOT EXISTS course_attempts (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        goal_id BIGINT NOT NULL,
        test_id BIGINT NOT NULL,
        kind TEXT NOT NULL,
        lesson_title TEXT NOT NULL DEFAULT '',
        score REAL NOT NULL,
        detail_json TEXT NOT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cattempt_user_goal ON course_attempts (user_id, goal_id)",

    # 课文追问笔记树（追问笔记树轮 2026-11-12）：parent_id 组树（NULL=锚在课文正文，
    # 非NULL=追问的追问，无限嵌套）；anchor_text=选中原文（前端文本匹配锚定，
    # 锚失效降级右栏索引）；服务端持久化，跨会话不丢（用户裁定「学习笔记本」定位）。
    """
    CREATE TABLE IF NOT EXISTS lesson_notes (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        lesson_id BIGINT NOT NULL,
        parent_id BIGINT,
        anchor_text TEXT NOT NULL DEFAULT '',
        question TEXT NOT NULL,
        answer_md TEXT NOT NULL DEFAULT '',
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lesson_notes_lesson ON lesson_notes (lesson_id, parent_id)",

    # 课级统一视觉资产（G2 课级资产统一轮 2026-11-19 用户裁定：两图合一+资产清单
    # 面板+课文实验预生成）：一课一套资产（原理图 N 张 + 实验 M 个，数量由大模型
    # 规划），黑板投屏与课文页只读展示读同一套数据，四处旧轨收敛到此表为唯一真相。
    # asset_key=课锚定键（kp:{id}/error:{id}/text:{hash}/lesson:{lid}/free 课=黑板
    # lesson_key）；UNIQUE(user_id, asset_key, kind, aidx) 并发规划防双插双扣分。
    # material 存起课时素材截断（重做/重启后再排产的原样事实源，不落新查依赖）。
    """
    CREATE TABLE IF NOT EXISTS lesson_assets (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        asset_key TEXT NOT NULL,
        kind TEXT NOT NULL,                           -- principle | lab
        aidx INTEGER NOT NULL,                        -- 同类内序号（1 起）
        title TEXT NOT NULL DEFAULT '',
        intent TEXT NOT NULL DEFAULT '',              -- 规划给的「这张图讲什么/学生动手验什么」
        material TEXT NOT NULL DEFAULT '',            -- 起课素材截断（≤9000 字，生成事实源）
        subject TEXT NOT NULL DEFAULT '通用',
        content_json TEXT NOT NULL DEFAULT '',        -- principle=舞台契约 / lab=interactive 契约
        state TEXT NOT NULL DEFAULT 'planned',        -- planned|generating|ready|error
        error_note TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        updated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE (user_id, asset_key, kind, aidx)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lasset_key ON lesson_assets (user_id, asset_key, kind, aidx)",

    # 课文知识点提取历史（画图硬纪律轮 2026-11-18）：本课提过哪些知识点持久留档，
    # 右栏「提取过」块可展开回看；同名重提不重复记（UNIQUE 三元组幂等跳过）。
    """
    CREATE TABLE IF NOT EXISTS lesson_extracts (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL,
        lesson_id BIGINT NOT NULL,
        point_name TEXT NOT NULL,
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE (user_id, lesson_id, point_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lesson_extracts_lesson ON lesson_extracts (lesson_id)",

    # ---- 资料库 × 目标驱动学习增强（2026-11-17；设计 docs/superpowers/specs/2026-11-17-material-goal-learning-design.md）----
    # materials：个人空间资料库（R3 裁定：不归属学科）；text_md 入库时一次性转好，
    # 之后生成不再碰原文件；toc_json 懒提取（R5），NULL=未建目录。
    """
    CREATE TABLE IF NOT EXISTS materials (
        id BIGSERIAL PRIMARY KEY,
        user_id TEXT NOT NULL DEFAULT '0001',
        title TEXT NOT NULL,
        kind TEXT NOT NULL,                            -- pdf|md|txt
        file_path TEXT NOT NULL,
        content_hash TEXT NOT NULL,                    -- 内容去重（课件归档同款机制）
        text_md TEXT,
        char_count INTEGER NOT NULL DEFAULT 0,         -- 全塞/清单配对自动路由依据
        toc_json TEXT,                                 -- 全量目录清单（懒提取缓存）
        status TEXT NOT NULL DEFAULT 'pending',        -- pending|ready|failed
        source TEXT NOT NULL DEFAULT 'upload',         -- upload（手动）|conv_temp（对话附件待转正）
        error TEXT NOT NULL DEFAULT '',
        created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_material_user ON materials (user_id, status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_material_hash ON materials (user_id, content_hash)",

    # 目标 ↔ 资料多对多：课程树「基于资料」徽章与删除引用提示的数据源（§4.2）
    """
    CREATE TABLE IF NOT EXISTS goal_materials (
        goal_id BIGINT NOT NULL,
        material_id BIGINT NOT NULL,
        PRIMARY KEY (goal_id, material_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gm_material ON goal_materials (material_id)",

    # 课文↔清单条目配对（2026-11-17 M3 路线 C）：toc_refs 为 JSON 数组 ["资料id:条目号"]；
    # 老课文/全塞路线恒 ''（零回归）。coverage_gap 存严格档对账未满清单（JSON，同格式），
    # 驱动前端「未覆盖考点」条与一键补齐入口（R8）。
    "ALTER TABLE course_lessons ADD COLUMN IF NOT EXISTS toc_refs TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE learning_goals ADD COLUMN IF NOT EXISTS coverage_gap TEXT NOT NULL DEFAULT ''",

    # 目标新参数（R6/R9）：时长=整门课总耗时；档位 ''=无资料（老目标零回归）
    "ALTER TABLE learning_goals ADD COLUMN IF NOT EXISTS study_hours INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE learning_goals ADD COLUMN IF NOT EXISTS focus_mode TEXT NOT NULL DEFAULT ''",

    # 时长自由输入+课程形态（2026-11-24 用户裁定）：study_minutes 取代 study_hours
    #（老行读时按 小时×60 回退，新行只写分钟列）；course_kind ''=体系化（现状口径）
    # | single=单节课（同一主题连讲，时长超单节上限自动拆成第1/2/…节）
    "ALTER TABLE learning_goals ADD COLUMN IF NOT EXISTS study_minutes INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE learning_goals ADD COLUMN IF NOT EXISTS course_kind TEXT NOT NULL DEFAULT ''",
]

# 主库拷贝顺序（外键虽未建，仍按依赖序保证数据语义）
MAIN_TABLES = [
    "users", "user_subjects", "knowledge_points", "practice_records",
    "error_questions", "notes", "knowledge_point_sources",
    "error_proficiency_history", "kp_proficiency_history", "memory_cards",
    "favorite_questions", "knowledge_mindmaps", "learning_paths",
    "micro_courses", "micro_scenes", "board_speech", "board_summaries",
    "learning_goals", "course_modules", "course_lessons", "course_tests", "course_attempts",
    "lesson_notes", "lesson_extracts", "materials", "goal_materials",
]
# practice 每用户库合并迁移的表（需注入 user_id）
PRACTICE_TABLES_WITH_USER = [
    "practice_sessions", "practice_submissions",
    "practice_evaluations", "practice_statistics",
]


# 幂等 DDL 防死锁参数（2026-11-17 事故：no-op ALTER 照拿 AccessExclusive，
# 与跨 LLM 调用持有 course_lessons 行锁的业务事务互等 → PG 检测到死锁）
DDL_LOCK_TIMEOUT_MS = 5000   # 单条 DDL 抢锁上限：快速失败，绝不做死锁循环成员
DDL_RETRIES = 3              # 锁类失败有界重试（业务事务临界段通常为秒级）
DDL_RETRY_WAIT = 2.0

_RE_ALTER_COL = re.compile(
    r"ALTER\s+TABLE\s+((?:[\"\w]+\.)?[\"\w]+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([\"\w]+)",
    re.IGNORECASE)
_RE_ALTER_DROPNN = re.compile(
    r"ALTER\s+TABLE\s+((?:[\"\w]+\.)?[\"\w]+)\s+ALTER\s+COLUMN\s+([\"\w]+)\s+DROP\s+NOT\s+NULL",
    re.IGNORECASE)
_RE_CREATE_INDEX = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?((?:[\"\w]+\.)?[\"\w]+)",
    re.IGNORECASE)
_RE_DROP_INDEX = re.compile(
    r"DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?((?:[\"\w]+\.)?[\"\w]+)",
    re.IGNORECASE)
# 重建对指纹：索引定义已含此子串即视为新版到位，DROP+CREATE 整对跳过
# （评审修W3：稳态重删重建会在两句间出现唯一索引空窗，同题双开防护瞬时失效）
# 注意：每新增一对 DROP+CREATE 重建，必须在此登记指纹，否则稳态会重开空窗
_REBUILD_FINGERPRINT = {"uq_mcourse_inflight": "topic_token"}


def _tname(raw: str) -> str:
    """表/索引名归一：去引号、取 schema 限定名末段、小写。"""
    return raw.split(".")[-1].strip('"').lower()


def init_postgres_schema(conn):
    """在（已是 lecturelearnloop 库的）PG 连接上幂等建表。

    防死锁口径：
    - 已存在的列/索引、已放宽的 NOT NULL、定义已到位的重建对整条跳过
      ——稳态下本函数对任何表零锁请求
      （ALTER COLUMN DROP NOT NULL 即使已可空也拿 AccessExclusive，2026-11-17 事故同源）；
    - 真正要执行的 DDL 每次尝试前置 lock_timeout 快速失败 + 有界重试（仅锁类错误），
      且逐条提交即时放锁，禁止多语句攒锁到一个大事务；
    - 结束后 RESET lock_timeout 并立即提交再归还连接池，防止污染后续业务语句。
    """
    cur = conn.cursor()
    try:
        have_cols = _existing_columns(cur)
        have_idx = _existing_index_defs(cur)
        for ddl in PG_TABLES:
            m = _RE_ALTER_COL.search(ddl)
            if m and (_tname(m.group(1)), _tname(m.group(2))) in have_cols:
                continue  # 列已存在：no-op ALTER 连锁都不请求
            d = _RE_ALTER_DROPNN.search(ddl)
            if d and have_cols.get((_tname(d.group(1)), _tname(d.group(2)))) is True:
                continue  # 已可空：DROP NOT NULL 无需重取大锁
            dr = _RE_DROP_INDEX.search(ddl)
            if dr:
                nm = _tname(dr.group(1))
                if nm not in have_idx:
                    continue  # 本来就没有：no-op DROP 不必执行
                fp = _REBUILD_FINGERPRINT.get(nm)
                if fp and fp in have_idx[nm]:
                    continue  # 定义已是新版：重建对整对跳过，稳态零锁无空窗
                have_idx.pop(nm)  # 旧定义：删后同步，配套 CREATE 重建照跑
            n = _RE_CREATE_INDEX.search(ddl)
            if n and _tname(n.group(1)) in have_idx:
                continue  # 索引已存在：同样跳过
            _exec_ddl(cur, conn, ddl)
    finally:
        try:
            cur.execute("RESET lock_timeout")
            conn.commit()  # RESET 必须落地（评审修W2：否则随 close 的 rollback 被抹掉，脏会话回池）
        except Exception:  # noqa: BLE001 桩连接/异常路径不影响归还
            pass
        cur.close()


def _existing_columns(cur):
    """(表,列) → 是否已可空；供 ADD COLUMN / DROP NOT NULL 幂等预检。"""
    cur.execute("SELECT table_name, column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = current_schema()")
    return {(r[0].lower(), r[1].lower()): str(r[2]).upper() == "YES"
            for r in cur.fetchall()}


def _existing_index_defs(cur):
    """索引名 → 定义文本；供幂等跳过与重建对指纹判定。"""
    cur.execute("SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema()")
    return {r[0].lower(): str(r[1]) for r in cur.fetchall()}


def _exec_ddl(cur, conn, ddl):
    last: Exception | None = None
    for attempt in range(DDL_RETRIES):
        try:
            # 每次尝试都在事务内重发 SET（评审修W1：池连接非 autocommit，
            # rollback 会抹掉事务内 SET，循环外发一次则重试裸奔）
            try:
                cur.execute("SET lock_timeout = '%d'" % DDL_LOCK_TIMEOUT_MS)
            except Exception:  # noqa: BLE001 不支持该参数的后端：清事务后照跑
                conn.rollback()
            cur.execute(ddl)
            conn.commit()  # 逐条提交：本条锁立即释放，不累积
            return
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            if not _is_lock_error(e):
                raise
            last = e
            if attempt < DDL_RETRIES - 1:  # 最后一次失败不再干等（二轮评审 Minor-1）
                time.sleep(DDL_RETRY_WAIT)
    raise last


def _is_lock_error(e) -> bool:
    msg = str(e).lower()
    return ("lock timeout" in msg or "deadlock" in msg
            or "canceling statement due to lock timeout" in msg)
