# 目标导向学习（体系化课程）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现"学 → 目标导向学习"：输入学习目标生成体系化课程，每课前测定详略生成针对性课文、学完后练，知识点/错题回流"练""记"。

**Architecture:** 新 SPA 页 learn_goals（左目标列表+右工作台）；后端新蓝图 routes_courses.py（HTTP+DB）+ services/course_service.py（LLM 编排+校验，无 DB）；判分落库复用 `kms.practice_manager.save_practice_record`，FSRS 复用 `fsrs_service.apply_review`，提取复用 `extract_and_process_knowledge_points` + `/api/knowledge/confirm` 口径。脑图页零改动。

**Tech Stack:** Flask + PostgreSQL(db_adapter, `?` 占位) + 原生 JS SPA 片段 + Tailwind cl- 设计系统 + dagre(本地 vendor) + marked/KaTeX/Mermaid(本地 vendor)。

**Spec:** `docs/superpowers/specs/2026-11-11-goal-driven-learning-design.md`（业务裁定 R1~R7 见其 §2）

## Global Constraints

- 所有 SQL 必须带 `user_id` 过滤（多用户隔离）；测试数据用 `"cg" + uuid4().hex[:8]` 独立测试用户/学科前缀，禁止污染正式数据
- 响应统一 `_ok/_err` 双层契约（`{success, data|error}`），路由全部 `@require_auth`，`user_id` 只取 `g.user_id`
- LLM 调用一律经 `course_service._llm(prompt, scene)`（内部 `call_llm`，请求上下文自动计费；积分不足抛 `credits_service.InsufficientCreditsError` → 端点回 402，同 routes_bridge L253-260 现例）
- LLM 输出不可信：全部走校验函数，不合格重试 1 次，再失败报错且**不落半套数据**；断言非空（外部服务空结果陷阱）
- 时间列 TEXT `'YYYY-MM-DD HH:MM:SS'`，默认值表达式与既有表逐字一致
- 禁止改动 `practice_materials.html`、`knowledge_management.py` 脑图/学习路径生成段
- 公共函数复用优先：判分落库只用 `save_practice_record`，FSRS 只用 `F.apply_review`，禁止重写
- 命令超时：pytest 单文件 ≤180s；真实 LLM 冒烟 ≤600s；超时立即 kill 并记掉坑笔记
- 每任务测试命令：在 `server/` 目录 `python -m pytest tests/test_course_<name>.py -v`

---

## M1 数据层 + 课程生成

### Task 1: Schema 五张新表

**Files:**
- Modify: `server/database/schema_postgres.py`（PG_TABLES 列表尾部追加；L382 附近表清单追加）
- Test: `server/tests/test_course_schema.py`

**Interfaces:**
- Produces: 表 `learning_goals / course_modules / course_lessons / course_tests / course_attempts`（列见 Spec §4，后续任务 SQL 以此为准）

- [ ] **Step 1: 写失败测试**

```python
# server/tests/test_course_schema.py
# -*- coding: utf-8 -*-
"""目标导向学习建表断言：五表存在 + 基本 CRUD 往返（? 占位经 db_adapter）。"""
import sys, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TABLES = ["learning_goals", "course_modules", "course_lessons", "course_tests", "course_attempts"]

def _conn():
    from database import db_adapter
    import config
    return db_adapter.get_connection(str(config.DB_PATH))

def test_tables_exist():
    from app import create_app
    create_app()  # 启动建表（IF NOT EXISTS 幂等）
    c = _conn()
    try
        for t in TABLES:
            assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] >= 0, t
    finally:
        c.close()

def test_roundtrip():
    c = _conn()
    tag = "cg" + uuid.uuid4().hex[:8]
    try:
        c.execute("INSERT INTO learning_goals (user_id, subject_name, goal_text) VALUES (?,?,?)",
                  (tag, tag + "_科", "测试目标"))
        gid = c.execute("SELECT id FROM learning_goals WHERE user_id=?", (tag,)).fetchone()[0]
        c.execute("INSERT INTO course_modules (goal_id, ord, title) VALUES (?,?,?)", (gid, 1, "模块一"))
        mid = c.execute("SELECT id FROM course_modules WHERE goal_id=?", (gid,)).fetchone()[0]
        c.execute("INSERT INTO course_lessons (module_id, ord, title, est_minutes) VALUES (?,?,?,?)",
                  (mid, 1, "课文一", 30))
        row = c.execute("SELECT status, regen_count FROM course_lessons WHERE module_id=?", (mid,)).fetchone()
        assert row[0] == "new" and row[1] == 0
    finally:
        for t, col in [("course_lessons", "module_id"), ("course_modules", "goal_id")]:
            pass  # 级联清理见下
        c.execute("DELETE FROM course_lessons WHERE module_id IN (SELECT id FROM course_modules WHERE goal_id=?)", (gid,))
        c.execute("DELETE FROM course_modules WHERE goal_id=?", (gid,))
        c.execute("DELETE FROM learning_goals WHERE id=?", (gid,))
        c.commit(); c.close()
```

（注：示例内 `try` 缺 `:` 的行为笔误提示——落地时以可运行版本提交；空 `for...pass` 段删除。）

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_course_schema.py -v` → 表不存在报错）
- [ ] **Step 3: 追加 DDL** 到 PG_TABLES 尾部（照 Spec §4 原文，含 5 表 + 5 索引 `idx_cg_user_subject / idx_cm_goal / idx_cl_module / idx_ct_lesson / idx_ct_module / idx_ca_user_goal`；表清单 L382 追加五个名字）
- [ ] **Step 4: 跑测试确认通过**
- [ ] **Step 5: Commit** `git add ... ; git commit -m "feat(course): 目标导向学习五表"`（提交动作执行前需用户点头，未点头则跳过并记录）

### Task 2: course_service LLM 编排核心（结构生成+校验）

**Files:**
- Create: `server/services/course_service.py`
- Test: `server/tests/test_course_gen.py`

**Interfaces:**
- Produces:
  - `_llm(prompt: str, scene: str) -> str`（测试 monkeypatch 缝）
  - `extract_json(text: str) -> Any`（剥 ``` 围栏）
  - `validate_course_structure(data: dict) -> dict` 规整 `{modules:[{title,description,lessons:[{title,description,est_minutes}]}]}`，违规抛 `CourseError(msg)`
  - `generate_course_structure(goal_text, subject_name, kp_overview: list[str]) -> dict`（重试 1 次）
  - `CourseError(Exception)`

- [ ] **Step 1: 写失败测试**

```python
# server/tests/test_course_gen.py
# -*- coding: utf-8 -*-
import sys, json, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from services import course_service as cs

def _mods(nm=4, nl=4):
    return {"modules": [{"title": f"模块{i}", "description": f"说明{i}",
            "lessons": [{"title": f"课文{i}-{j}", "description": "d", "est_minutes": 30} for j in range(nl)]}
            for i in range(nm)]}

def test_validate_ok():
    out = cs.validate_course_structure(_mods())
    assert len(out["modules"]) == 4 and out["modules"][0]["lessons"][0]["est_minutes"] == 30

@pytest.mark.parametrize("bad", [
    {}, {"modules": []}, {"modules": [{"title": "m", "lessons": []}] * 3},
    {"modules": [{"title": "", "lessons": [{"title": "l", "est_minutes": 30}] * 3]} for _ in range(3)],
    {"modules": [dict(_mods(1, 1)["modules"][0], est_bad=1)] * 3},
])
def test_validate_reject(bad):
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(bad)

def test_validate_est_hours_whitelist():
    d = _mods(); d["modules"][0]["lessons"][0]["est_minutes"] = 37
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(d)

def test_validate_dup_title():
    d = _mods(); d["modules"][1]["lessons"][0]["title"] = d["modules"][0]["lessons"][0]["title"]
    with pytest.raises(cs.CourseError):
        cs.validate_course_structure(d)

def test_generate_retry_then_fail(monkeypatch):
    calls = []
    def fake(p, scene=""):
        calls.append(1)
        return "not json"
    monkeypatch.setattr(cs, "_llm", fake)
    with pytest.raises(cs.CourseError):
        cs.generate_course_structure("学X", "机器", [])
    assert len(calls) == 2  # 重试 1 次后放弃

def test_generate_fenced_json(monkeypatch):
    def fake(p, scene=""):
        return "```json\n" + json.dumps(_mods()) + "\n```"
    monkeypatch.setattr(cs, "_llm", fake)
    out = cs.generate_course_structure("学X", "机器", ["过拟合"])
    assert out["modules"][0]["title"] == "模块0"
```

- [ ] **Step 2: 跑测试确认失败**（模块不存在）
- [ ] **Step 3: 实现 course_service.py 首批**：`CourseError`、`_llm`（`from llm_provider_factory import call_llm; return call_llm(prompt, scene=scene)`）、`extract_json`（剥围栏参考 knowledge_management L186-194）、`validate_course_structure`（模块 3~8、每模块课文 3~8、标题非空全局去重、est∈{15,30,45,60} 缺省 30、description 缺省 ""）、`generate_course_structure`（提示词含目标原文、学科、已有知识点概览，要求"只输出 JSON"；解析/校验失败重试 1 次，异常统一 `CourseError`）
- [ ] **Step 4: 跑测试确认通过**
- [ ] **Step 5: Commit**（同上口径）

### Task 3: routes_courses 蓝图 + 目标 API

**Files:**
- Create: `server/routes_courses.py`
- Modify: `server/app.py`（import + `app.register_blueprint(courses_bp)`，紧跟 board_bp 注册行）
- Test: `server/tests/test_course_api.py`

**Interfaces:**
- Consumes: Task2 `cs.generate_course_structure / cs.CourseError`
- Produces: `GET/POST /api/course/goals`、`DELETE /api/course/goals/<id>`、`GET /api/course/goals/<id>/tree`；tree 返回 `{goal:{...}, modules:[{id,ord,title,description,lessons:[{id,ord,title,description,est_minutes,status,content_mode,pretest_score,regen_count}]}], progress:{done,total}}`
- DB 函数（本任务实现于 routes_courses 内部私有，后续任务沿用）：`_goal_row / _tree_rows(conn, goal_id, user_id)`

- [ ] **Step 1: 写失败测试**（Flask test client，模式照抄 tests/test_p3_description.py L21-38：`client` fixture + 注册独立用户 `au` + `_h(token)`；monkeypatch `course_service._llm` 返回固定课程 JSON）

```python
# 断言要点（写为 test_course_api.py 用例）：
# test_create_goal: POST /api/course/goals {subject_name, goal_text} → data.goal.id 存在、
#   tree 有 4 模块×4 课、progress.total==16；学科不存在时自动建 user_subjects 行
# test_list_goals: GET → 仅本用户的课（另一测试用户不可见，隔离断言）
# test_insufficient_credits: monkeypatch _llm 抛 credits_service.InsufficientCreditsError(balance=1)
#   → 402 且 data.credits_insufficient True（照 routes_knowledge L257-260 现例）
# test_llm_invalid_twice: _llm 恒返垃圾 → success False + error 非空 + 库中无残留 goal（draft 不落库）
# test_delete_goal: DELETE → 五表关联行清干净；practice_records/error_questions 不动（独立资产）
```

- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**：蓝图 + 四个端点。POST 流程：参数校验（goal_text≥4 字）→ 取学科已有知识点名概览（`SELECT point_name FROM knowledge_points WHERE user_id=? AND subject_name=? LIMIT 200`）→ `generate_course_structure` → 单事务插 goals/modules/lessons → `_ok({...tree})`。失败路径不落库。DELETE 按 goal→modules→lessons→tests/attempts 级联删（practice/error 表不动，Spec §5）
- [ ] **Step 3b: 学科删除连带防护（Spec §9）**：在现有学科删除端点（routes_knowledge 删学科处）前插检查：该学科存在 status!='done' 课文所属目标时 `_err("该学科有未完成的目标导向学习课程", 409)`；测试加一例：建目标后删学科 409，删目标后可删
- [ ] **Step 4: 跑测试确认通过**
- [ ] **Step 5: Commit**

---

## M2 课文闭环

### Task 4: 题包生成/校验 + 详略判定

**Files:**
- Modify: `server/services/course_service.py`
- Test: `server/tests/test_course_quiz.py`

**Interfaces:**
- Produces:
  - `validate_questions(data, n_min=4, n_max=10) -> list` 规整 `[{stem, options:[4str], answer_index:int, kp_name, explanation}]`，违规抛 CourseError
  - `generate_test_pack(kind: str, source_text: str, n: int) -> list`（kind∈{pretest,postquiz,moduleexam}，三种提示词模板；重试 1 次）
  - `decide_mode(score: float) -> str`（`>=1.0 → 'concise'`，否则 `'full'`）

- [ ] **Step 1: 写失败测试**

```python
# test_course_quiz.py 断言：
# validate: 正常4题通过；选项数!=4、answer_index 越界/非int、stem 空、kp_name 空、题数<n_min → CourseError
# generate_test_pack: monkeypatch 首次返垃圾二次返好 JSON → 返回 4 题（验证重试）
# decide_mode: 1.0→concise；0.75→full；0.0→full
```

- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**（题包 JSON 契约含 `explanation`，判分后错题入池要带解析；pretest 提示词强调"考概念理解，4 题覆盖该课核心"，postquiz 基于课文全文，moduleexam 6~10 题覆盖各课文）
- [ ] **Step 4: 跑测试确认通过**
- [ ] **Step 5: Commit**

### Task 5: 课文生成 + 状态机 + 幂等 + 重生成限次

**Files:**
- Modify: `server/services/course_service.py`
- Test: `server/tests/test_course_md.py`

**Interfaces:**
- Produces:
  - `validate_lesson_md(text) -> str`（非空、去围栏、长度 200~8000，违规 CourseError）
  - `generate_lesson_md(subject, title, description, mode, wrong_points: list[str]) -> str`（full 模式提示词要求"错题概念置顶独立章节详讲+举例"；concise 模式"要点摘要为主"；结构：概览/核心概念/范例/重点摘要）
  - 状态机常量 `LESSON_FLOW = {'new': 'pretested', 'pretested': 'content_ready', 'content_ready': 'learned', 'learned': 'done'}`（routes 用；非法跳转抛 CourseError）
  - `advance_lesson(conn, lesson_id, user_id, to_status)`（只允许按 flow 前进一步或原地；done_time 在 →done 时写）

- [ ] **Step 1: 写失败测试**（monkeypatch _llm 返固定 MD；断言：空 MD/超短/超长拒收；advance 跳步 new→content_ready 抛错；重复 advance 原地幂等）
- [ ] **Step 2~5:** 失败→实现→通过→Commit

### Task 6: 判分落库链（R3/R7 核心）

**Files:**
- Modify: `server/services/course_service.py`（纯逻辑部分）+ `server/routes_courses.py`（DB 编排）
- Test: `server/tests/test_course_grade.py`

**Interfaces:**
- Consumes: `kms.practice_manager.save_practice_record(...)`（knowledge_management L897 现签名）、`F.apply_review(kind, ref_id, user_id, rating, now=, conn=, mastery_cap=)`、`F.mastery_view`
- Produces（routes_courses 内）:
  - `_resolve_kp_id(conn, user_id, subject, kp_name) -> (kp_id, created)`：精确名匹配→复用；`similarity_matcher.rank_matches` 阈值内（复用 routes_bridge /api/knowledge/similar 同套阈值口径）→复用；否则 INSERT knowledge_points（core_description=`f"目标导向学习自动建档：{kp_name}"`，mastery_score 50）
  - `grade_pack(user_id, subject, pack, answers) -> dict`：逐题判分→`save_practice_record(subject, kp_id, stem, user_ans, ok, user_id, correct_ans, expl, question_type='single', options=opts, difficulty_score=None)`（答错自动入池，同题不堆行由该函数内部处理）→错题行 `F.apply_review('error', eid, ...)`（eid 用 `kms.practice_manager.get_error_id_for_record` 回查）→按 kp 分组 `F.apply_review('kp', ...)`（min(ratings)+正确率封顶，同 routes_bridge L3299-3302 现口径）→插 course_attempts→返回 `{score, per_question:[{stem, options, user_answer, correct_answer_index, is_correct, kp_name}], mode}`；kp 建档失败不阻断落库（kp_id=None 仍写流水——列已可空，schema L143-144）
  - 判分后失效该学科脑图/学习路径缓存（同 routes_bridge L1680 现例：`kms.clear_mindmap_cache / clear_learning_path_cache`，try 包裹不阻断）

- [ ] **Step 1: 写失败测试**（独立测试用户+学科；monkeypatch _llm 出题；直接调 grade_pack：断言 practice_records 行数=题数、答错→error_questions 有行且 source 默认、kp 自动建档（created=True 第二次同名复用 created=False）、course_attempts 落一行 score 正确、apply_review 被调用（monkeypatch 计数）、幂等：同题再答错不堆错题行）
- [ ] **Step 2~5:** 失败→实现→通过→Commit

### Task 7: pretest/postquiz/exam API 端点

**Files:**
- Modify: `server/routes_courses.py`
- Test: `server/tests/test_course_flow.py`

**Interfaces:**
- Consumes: Task4 `generate_test_pack/decide_mode`、Task5 `generate_lesson_md/advance_lesson`、Task6 `grade_pack`
- Produces:
  - `GET /api/course/lessons/<id>/pretest`：无题包则生成并插 course_tests；已有直接回
  - `POST /api/course/lessons/<id>/pretest`：body `{answers:[0..3]}` → grade_pack → `advance(pretested)` → `decide_mode(score)` → 无 content_md 则 generate_lesson_md 落库（content_mode）→ `advance(content_ready)` → 返回 `{score, per_question, mode, lesson:{content_md,...}}`（"测完即出内容"一次请求，Spec §5）；已有 content_md 时不重生成不重烧积分（幂等）
  - `POST .../regenerate`：regen_count>=3 → 400；否则重写 content_md、regen_count+1（保留前测数据）
  - `POST .../pretest` 支持 `reset=true`（Spec §9 重新前测）：删该课文旧 pretest 题包重新生成（历史 attempt 行保留不删），响应带"将再次消耗积分"标记字段 `credits_note` 由计费层自动附带
  - `GET/POST .../postquiz`：GET 同 pretest 模式；POST 判分后不自动置 learned→done 由 `POST .../complete` 触发（读课文+做完练习后用户点完成）
  - `POST /api/course/lessons/<id>/read`：content_ready → learned
  - `GET/POST /api/course/modules/<id>/exam`：跨课文题包，kind=moduleexam
- [ ] **Step 1: 写失败测试**（mock LLM 全链路：新建目标→取 pretest→交卷→响应含 content_md→再进 pretest GET 不再产生新 course_tests 行→postquiz 判分→complete 前状态检查；regen 第 4 次 400；answers 长度/值非法 400）
- [ ] **Step 2~5:** 失败→实现→通过→Commit

---

## M3 前端

### Task 8: 侧边栏"学"flyout + 页面注册 + learn_goals 骨架

**Files:**
- Modify: `server/templates/components/sidebar.html`（L14-17 "学"父项包 `<div class="relative group">` + flyout 两项，结构照抄"练" L19-43）
- Modify: `server/routes_pages.py`（`_SPA_PAGES` 加 `"/learn_goals": "learn_goals"`；`_FRAGMENT_IDS` 加 `"learn_goals"`；新增 `/learn_goals` 路由照 L104-107 模式）
- Modify: `server/templates/spa_layout.html`（L114-118 `_map` 加 `learn_goals: 'learn_goals'`）
- Create: `server/templates/pages/learn_goals.html`（裸片段）
- Test: `server/tests/test_course_page_reg.py` + 内联 JS 语法自检流程（前端内联 JS 语法自检：node --check 提取段）

**Interfaces:**
- Produces: 页面骨架 DOM id：`cgGoalList / cgNewGoalBtn / cgWorkbench / cgTabMap / cgTabOutline / cgTabHistory`；请求函数 `cgGet/cgPost`（照 pm_pages.js L34-45 模式，token 用全局 `llGetToken()`）
- 侧边栏二级项文案：`笔记学习`（→online_course_notes）、`目标导向学习`（→learn_goals）；"学"父项直达目标页 `learn_goals`（与"练"直达总览同语义）

- [ ] **Step 1: 后端注册断言测试**：GET /learn_goals 200 且含 `cgWorkbench`；GET /fragments/learn_goals 成功；/online_course 不受影响
- [ ] **Step 2: 失败→实现（骨架：左列表+空态"输入学习目标开始"+新建弹窗（目标描述+学科下拉可新建，复用 /api/subjects 现端点））→通过**
- [ ] **Step 3: JS 语法自检 + Commit**

### Task 9: 课程地图（dagre 树）+ 大纲视图

**Files:**
- Modify: `server/templates/pages/learn_goals.html`

**Interfaces:**
- Consumes: `GET /api/course/goals/<id>/tree`（Task3 契约）；`/static/vendor/dagre.min.js`
- Produces: `renderCourseTree(tree)` SVG 分层：目标根→模块→课文；节点色=状态（灰 new/黄 pretested·content_ready/绿 learned/蓝 done 前模块考语义，图例 HTML 悬浮卡 `cgLegend`）；点课文节点回调 `openLesson(lessonId)`（Task10 实现，本任务先 console 占位断言用）；`renderCourseOutline(tree)` 折叠列表（模块头 0/n + 课文行状态点）；Tab 切换 `switchCgView(mode)` 复位状态

- [ ] **Step 1: CDP 断言脚本**（照 desktop/cdp_shot.js 与 server/tests/_lp_tree_assert.js 模式）：注入固定 tree JSON → 断言节点/连线数、Tab 切换、点节点回调触发；截图存 `design/walkthrough/course_tree_v1.jpg` 识图核对
- [ ] **Step 2: 实现→断言通过→Commit**

### Task 10: 课文工作台五步流程 UI

**Files:**
- Modify: `server/templates/pages/learn_goals.html`

**Interfaces:**
- Consumes: Task7 全部端点；MD 渲染库（marked/KaTeX/hljs 本地 vendor 引用路径照 online_course_notes.html 头部 script 清单）
- Produces: 覆盖层抽屉 `cgLessonDrawer`，步骤条 `cgSteps`（前测→生成中→阅读→后练→完成）；`renderQuiz(pack, onSubmit)` 通用 4 题单选渲染组件（前测/后练/模块考共用，DRY）；`renderLessonMd(md)` → marked+公式+高亮+右侧目录（TOC 由 h2/h3 生成）；已学课文再进直接落阅读步；"标记完成"按钮 → Task12 提取确认流 → `POST .../complete`

- [ ] **Step 1: 断言**（CDP：mock 数据走完整步序 DOM 状态；再进已学课文不请求 pretest 生成接口——网络断言）
- [ ] **Step 2: 实现→通过→Commit**

### Task 11: 外围 UI（重生成/成绩历史/模块考/课内问答/扩展）

**Files:**
- Modify: `server/templates/pages/learn_goals.html`
- Modify: `server/routes_courses.py`（补 `GET /api/course/goals/<id>/attempts`、`POST .../extend`、`POST /api/course/lessons/<id>/chat`）

**Interfaces:**
- Produces: 历史 Tab 表格（时间/类型/课文/得分，行展开 detail_json 错题）；模块节点 Exam 入口（renderQuiz 复用）；问答侧栏 `cgChatPanel`（消息列表+输入框，历史前端持有整包回传，无服务端会话表）；扩展弹窗（追加模块/追加课文二选一）；重生成按钮（regen_count 显示"已重生成 n/3"）
- chat 端点：提示词=课文全文+问答历史+新问题，`_llm(prompt, scene='课内AI问答')`，返回 `{answer}`；空回答抛错（非空断言）

- [ ] **Step 1: 断言**（attempts API 契约；extend 追加不覆盖（旧 lesson id 不变）；chat mock 断言上下文含课文片段与空回答报错）
- [ ] **Step 2: 实现→通过→Commit**

---

## M4 打通

### Task 12: 知识点提取确认 + complete 端点

**Files:**
- Modify: `server/routes_courses.py`
- Test: `server/tests/test_course_extract.py`

**Interfaces:**
- Consumes: `kms.extract_and_process_knowledge_points(subject, content_md, user_id)`（返回 processed_points 包装结构，取内层 `extracted_point` 口径见 routes_bridge L822-832 现例）；入库确认走现有 `POST /api/knowledge/confirm`（routes_knowledge L490 `confirm_knowledge_points`，前端确认 UI 语义同现有提取页）
- Produces: `POST /api/course/lessons/<id>/extract`（返回 `{points:[{name,description,category,importance,match_status,similar_count}]}`，空提取报错）；`POST /api/course/lessons/<id>/complete`（要求 status==learned 且 postquiz 已有 attempt → advance done）

- [ ] **Step 1: 写失败测试**（mock 提取返回 2 点→断言解包结构正确、无 LLM 时 402 透传；complete 状态机拒绝跳步）
- [ ] **Step 2~5:** 失败→实现→通过→Commit
- [ ] 前端接线已在 Task10 预留"标记完成"流：弹确认列表（复用现有确认交互文案，合并/新建选择）→ POST /api/knowledge/confirm → complete

---

## M5 收尾

### Task 13: 全量回归 + 真实冒烟 + 评审 + 文档

- [ ] **Step 1:** `python -m pytest tests/test_course_*.py -v` 全绿；再跑既有全量 `python -m pytest tests -x -q --timeout=300`（超时设 1800s，超时 kill 记掉坑笔记）
- [ ] **Step 2: 真实 LLM 冒烟一次**（测试用户）：建目标"从零学习机器学习"→ 校验真实生成结构合法 → 前测→课文真实产出（公式渲染截图 `design/walkthrough/course_real_smoke.jpg` 识图核对）→ debug_trace.jsonl 全链路节点检查
- [ ] **Step 3: CDP 端到端黑盒**：真实点击走完 一课全流程+模块考+历史回看；断言"练/记"页可见课程错题与知识点
- [ ] **Step 4: CodeReview 子代理**（范围：本计划全部 diff），阻塞项修复≤3 轮
- [ ] **Step 5: 文档**：`docs/开发日志/2026-11-11-目标导向学习.md`（业务语言详述规则闭环）、`docs/业务规则/业务规则总览.md` 追加课程流程节、掉坑笔记（如有新坑）
- [ ] **Step 6: 交付汇报**：验收步骤 + 改动文件清单 + 已知限制

## Test Plan 汇总

白盒：每任务 CodeReview 口径由 Task13 Step4 统一子代理评审（各任务内测试即白盒断言）；黑盒：断言测试 8 个文件（schema/gen/api/quiz/md/grade/flow/extract）+ CDP 两脚本 + 真实冒烟；全部 mock LLM，仅冒烟烧真实积分（用户已见 R 表默认接受）。

## Assumptions

- 提交 git 需用户点头（Task 步骤中 Commit 均标注）；未点头则全部改动留在工作树
- `similarity_matcher.rank_matches` 阈值沿用现有 similar 端点默认，不新调参
- 真实冒烟若积分不足，冒烟步骤降级为"用户充值后补跑"并明确告知，其余全绿照常交付
