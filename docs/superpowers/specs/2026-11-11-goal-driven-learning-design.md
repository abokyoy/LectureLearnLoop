# 目标导向学习（体系化课程）设计文档

> 状态：用户已裁定设计通过（2026-11-11 六节全部通过）
> 参考产品：A-Learn（app.a-learn.com）——学习目标 → AI 生成课程 → 课文 → 测验 → 进度地图

## 1. 背景与目标

现有"学"菜单直达网课笔记（资料夹，以用户资料为中心）。本次新增第二种学习驱动方式：**以学习目标为中心，AI 生成体系化课程并推动完整学习闭环**。

一句话目标：用户输入学习目标，系统生成"模块→课文"课程树；每课先前测定详略、再生成针对性课文、学完后练，产出知识点与错题回流"练""记"体系。

### 非目标（明确不做）

- "从脑图练"页面（practice_materials.html 三视图）**零改动**
- 不做划词高亮、课文导出、笔记面板（A-Learn 有此三项，首批不含）
- 课文不写入用户资料夹（vault），只存数据库
- 不做移动端适配（Web/Electron 桌面优先，遵循多端架构原则）

## 2. 用户裁定记录（业务规则，全部已确认）

| # | 议题 | 裁定 |
|---|------|------|
| R1 | 课程与学科关系 | 一学科多门课；新建目标时选定归属学科（可顺带新建学科） |
| R2 | 前测与课文关系 | 分数决定详略：全对→精简版（要点摘要）；有错→完整版，错题概念置顶详讲+多举例 |
| R3 | 测试数据去向 | 前测+后练**都**接入练习记录/错题本/FSRS 复习体系 |
| R4 | 知识点提取 | 每课标记完成时自动提取，走现有"相似匹配→用户确认→入库"，不确认不入库 |
| R5 | 外围功能首批 | 模块考试、课文重生成、扩展课程、成绩历史、课内 AI 问答**全做** |
| R6 | 功能定位 | 不挂脑图页 Tab；"学"改为二级菜单：笔记学习 + **目标导向学习**（独立 SPA 页） |
| R7 | 前测错题的知识点挂载 | 出题时 LLM 同时给出每题知识点名称；判分时库中无对应知识点则先建（走相似匹配）再落错题，保证 R3 可执行 |

## 3. 总体架构

```
侧边栏"学"（改为 hover flyout，与"练/记"同款实现）
 ├─ 笔记学习      → online_course_notes（现有，不动）
 └─ 目标导向学习  → 新 SPA 页面 learn_goals
      左侧：学习目标列表（新建/切换/删除）
      右侧：所选目标的全流程工作台（课程树/大纲 → 课文 → 测试 → 问答 → 历史）

后端
 server/services/course_service.py     新增：课程编排核心（生成/校验/状态机）
 server/routes_courses.py              新增：/api/course/* REST 路由（Bearer JWT，_ok/_err 契约）
 server/templates/pages/learn_goals.html 新增：SPA 片段页
 LLM 调用与计费    复用 routes_bridge._llm_call + credits_service（不足 402 现有机制）
 判题/练习落库     复用 practice_service / practice_records / error_questions / FSRS(decay_flush 等)
 知识点提取入库    复用 knowledge_management.extract_and_process_knowledge_points + 相似匹配确认流
 MD 渲染          复用 marked + KaTeX + Mermaid + hljs 组合（新页自引入，同 online_course_notes 实现路径）
 树渲染           复用 /static/vendor/dagre.min.js（技能树同款分层布局）
```

接入点（均为已核实的现有机制）：
- `routes_pages.py`：`_SPA_PAGES` 加 `/learn_goals`，`_FRAGMENT_IDS` 加 `learn_goals`
- `sidebar.html`："学"父项包一层 `relative group` + flyout（复制"练"的结构）
- `spa_layout.html`：`handleMenuClick` 映射表加 `learn_goals`
- `database/schema_postgres.py`：追加 5 张表 + 注册表清单追加

## 4. 数据模型（PostgreSQL，遵循现有表规范：user_id TEXT 默认 '0001'、时间 TEXT、BIGSERIAL）

```sql
-- 学习目标（=一门课程）
CREATE TABLE IF NOT EXISTS learning_goals (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '0001',
    subject_name TEXT NOT NULL,            -- 归属学科（R1），产出回流键
    goal_text TEXT NOT NULL,               -- 用户输入的学习目标描述
    status TEXT NOT NULL DEFAULT 'draft',  -- draft|ready（生成成功=ready）
    created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
);

-- 模块
CREATE TABLE IF NOT EXISTS course_modules (
    id BIGSERIAL PRIMARY KEY,
    goal_id BIGINT NOT NULL,               -- learning_goals.id
    ord INTEGER NOT NULL,                  -- 模块顺序
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT ''
);

-- 课文
CREATE TABLE IF NOT EXISTS course_lessons (
    id BIGSERIAL PRIMARY KEY,
    module_id BIGINT NOT NULL,             -- course_modules.id
    ord INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    est_minutes INTEGER NOT NULL DEFAULT 30,
    status TEXT NOT NULL DEFAULT 'new',    -- new(未测)|pretested(前测完待生成)|content_ready(课文已生成)|learned(已读完)|done(后练+提取完成)
    content_md TEXT,                       -- 针对性课文（生成后持久化，再进不重烧积分）
    content_mode TEXT,                     -- full|concise（R2 判定结果落库，可回看档位）
    pretest_score REAL,                    -- 前测得分 0~1（详略判定依据）
    regen_count INTEGER NOT NULL DEFAULT 0,-- 重生成次数（限 3）
    done_time TEXT
);

-- 题目包（前测/后练/模块考试统一结构）
CREATE TABLE IF NOT EXISTS course_tests (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL,                    -- pretest|postquiz|moduleexam
    lesson_id BIGINT,                      -- pretest/postquiz 挂课文
    module_id BIGINT,                      -- moduleexam 挂模块
    questions_json TEXT NOT NULL,          -- 校验后的题目数组（见 §6 契约）
    generated_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
);

-- 成绩历史（R5 历史页数据源；每次作答一行，可重测留全记录）
CREATE TABLE IF NOT EXISTS course_attempts (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '0001',
    goal_id BIGINT NOT NULL,
    test_id BIGINT NOT NULL,
    kind TEXT NOT NULL,                    -- 冗余自 course_tests.kind，列表免联表
    lesson_title TEXT NOT NULL DEFAULT '', -- 快照（课文改名不影响历史）
    score REAL NOT NULL,                   -- 0~1
    detail_json TEXT NOT NULL,             -- 逐题：题目/用户答案/正确答案/对错/知识点名
    created_time TEXT DEFAULT (to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS'))
);
```

索引：`course_modules(goal_id)`、`course_lessons(module_id)`、`course_tests(lesson_id)`、`course_tests(module_id)`、`course_attempts(user_id, goal_id)`。

## 5. API 设计（routes_courses.py，前缀 /api/course，全部 @require_auth，返回走现有 _ok/_err）

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/course/goals` | GET | 目标列表（含进度 n/m 课完成、学科名） |
| `/api/course/goals` | POST | 新建目标 `{subject_name, goal_text}` → **同步生成课程结构**（LLM），返回目标+树 |
| `/api/course/goals/<id>` | DELETE | 删除目标（级联删模块/课文/题包/历史；练习/错题/知识点是独立资产，**不随删**） |
| `/api/course/goals/<id>/tree` | GET | 课程树（模块+课文+状态+进度） |
| `/api/course/lessons/<id>` | GET | 课文详情（含 content_md、状态、前测分） |
| `/api/course/lessons/<id>/pretest` | GET/POST | GET 取/生成前测题包；POST 交卷 → 判分落库 + R7 建知识点关联 + 返回详略判定与课文（**未生成则触发生成**，一次请求完成"测完即出内容"） |
| `/api/course/lessons/<id>/postquiz` | GET/POST | 同上：课后小练习，判分落练习记录/错题 |
| `/api/course/lessons/<id>/regenerate` | POST | 重生成课文（保留前测结果，仅重写内容；regen_count≥3 拒绝） |
| `/api/course/lessons/<id>/extract` | POST | 标记完成时触发：提取知识点，返回 processed_points（相似匹配结果，供前端确认） |
| `/api/course/lessons/<id>/confirm-points` | POST | 用户确认入库（复用现有确认落库路径） |
| `/api/course/lessons/<id>/chat` | POST | 课内 AI 问答（课文全文上下文，会话历史前端持有并回传） |
| `/api/course/modules/<id>/exam` | GET/POST | 模块考试取题/交卷 |
| `/api/course/goals/<id>/extend` | POST | 扩展课程 `{action: add_module|add_lesson, module_id?}`，LLM 基于现有结构续生成，追加不覆盖 |
| `/api/course/goals/<id>/attempts` | GET | 成绩历史列表（点开详情用 detail_json） |

## 6. LLM 编排契约（course_service.py）

所有生成任务统一模式：`提示词 → _llm_call → JSON 解析清洗 → 校验断言 → 不合格重试 1 次 → 仍不合格报错（不写脏数据）`。计费/日志走现有 credits_service + llm_logger + debug_trace.jsonl。

| 任务 | 输入 | 输出契约（JSON） | 关键校验 |
|------|------|-----------------|---------|
| 课程生成 | 目标描述、学科、该学科已有知识点名称概览（避免与已会内容重复堆砌） | `{modules:[{title,description,lessons:[{title,description,est_minutes}]}]}` | 模块 3~8 个、每模块课文 3~8 篇、est∈{15,30,45,60}、标题非空去重 |
| 前测出题 | 课文标题+说明 | `{questions:[{stem,options[4],answer_index,kp_name}]}`，4 题 | 选项恰 4、answer_index 合法、kp_name 非空（R7 依赖） |
| 课文生成 | 课文标题+说明、前测逐题对错+kp_name、详略档位、学科 | **MD 正文**（结构：概览→核心概念→范例→重点摘要；错题概念置顶"你需要重点看"节） | 非空、长度上限约束（篇幅控制规范）、无占位符残留 |
| 后练出题 | 课文 MD | 同前测结构 | 同上 |
| 模块考试 | 模块内全部课文标题+说明 | 6~10 题，同前测结构 | 同上 |
| 知识点提取 | 课文 MD | 复用现有提取链路（不新造） | 现有校验 |
| 课内问答 | 课文 MD+历史+当前问题 | 回答文本 | 非空断言 |
| 扩展课程 | 现有课程骨架 JSON+用户补充意图（可空） | 同课程生成契约（仅新增部分） | 同上，ord 续排 |

详略判定规则（R2，纯代码，不咨询 LLM）：`pretest_score == 1.0 → concise`；`< 1.0 → full`（错题 kp_name 列表进提示词，要求置顶详讲并举例）。

## 7. 前端交互（learn_goals.html，SPA 片段，Tailwind 现有 cl- 设计系统）

页面布局：左 240px 目标列表（+新建按钮）；右侧工作台。工作台顶部 Tab：`课程地图 | 大纲 | 成绩历史`（地图=树图，dagre 分层：目标→模块→课文，节点色=课文状态；大纲=A-Learn Outline 式折叠列表；两视图同数据）。

课文状态色：灰=未开始、黄=前测完成待学、绿=已学、蓝=模块考（与技能树图例语义对齐，降低认知成本）。

点课文节点 → 右侧抽屉式课文工作台（页内覆盖层，不跳路由），内部步骤条：
```
① 前测（4题单选，即交即判）→ ② 生成中 loading（真实进度提示）→ ③ 课文阅读（MD 渲染+右侧目录+AI 问答侧栏+重生成按钮）
→ ④ 课后小练习（4题）→ ⑤ 标记完成 → 提取知识点确认弹窗（复用现有相似匹配确认 UI 语义）→ 状态=done
```
再进已学课文：直接 ③，不重复测/生成（数据都在库）。
模块考：模块节点上"Exam"入口，全部课文 done 前也可考（不强制，测了给参考）。

删除目标、扩展课程、新建目标均在目标列表/工作台头部按钮，操作前 confirm。

## 8. 与"练""记"打通（R3/R7 落地路径）

- 前测/后练/模块考每题判分后：答对→`practice_records` 落一条；答错→`practice_records`+`error_questions` 各落一条，`knowledge_point_id` 按 R7 取得（已有→复用；没有→相似匹配阈值内合并，否则新建，来源标记课程）
- FSRS：判分走现有练习链路即自然计入知识点/错题复习调度（不另写调度）
- 知识点入库后："从知识点练""记知识点"、脑图/技能树（下次重新生成时）自然包含，**不主动改 learning_paths/knowledge_mindmaps 缓存**
- 错题带"来源课程/课文"标记字段（error_questions 现有 source 机制扩展，如 `course`），错题本可显示徽章

## 9. 错误处理与边界

| 场景 | 处置 |
|------|------|
| 积分不足 | 现有 InsufficientCreditsError→402→前端统一提示（所有 LLM 动作前置检查由计费层兜） |
| LLM 返回非法 JSON/缺字段 | 清洗+重试 1 次，仍败→报错，**不落半套数据**；目标生成失败→该 goal 标 draft，提供"重试生成" |
| 课文生成超时 | 沿用现有 LLM 超时设置；失败时前测成绩保留（重进直接重试生成，不重测） |
| 并发重复点击 | 前端按钮置灰+后端 lesson 状态机幂等（已 content_ready 不再触发生成） |
| 学科删除连带 | 现有学科删除流程需检查：有未完成目标时提示（不静默删课程） |
| 重测 | 提供"重新前测"（消耗积分，明确提示；旧课文保留，可再重生成）|

## 10. 测试计划（遵循 1:1 开发/测试时间比）

1. **后端断言测试**（pytest，mock `_llm_call`）：课程生成校验（非法模块数/选项/重复标题拒收）、详略判定边界（全对/一对一错/全错）、R7 知识点建/合并/落错题链路、重生成限次、扩展追加不覆盖、删除级联范围、API 契约解包
2. **CDP 端到端**（真实 Electron/浏览器 + 真实 LLM 一次冒烟）：新建目标→树渲染→点课文→前测→课文渲染（公式/目录）→后练→提取确认→去"练/记"页验证回流可见
3. `debug_trace.jsonl` 全链路节点自检；截图核对 UI
4. 独立 CodeReview 子代理评审（逻辑/安全/架构一致/边界），阻塞项修满 3 轮内

## 11. 已知限制与后续候选

- 课文质量、题目质量取决于 LLM（已做结构校验，教育学质量无法机器断言）
- 首批不做：划词高亮、笔记、导出、课程内多学科混合目标
- "重新前测"会再次消耗积分，UI 必须明示
- A-Learn 的 Map 可拖拽编辑布局（Edit Layout），首批树图为只读自动布局

## 12. 里程碑切分（供实施计划展开）

1. M1 数据层+course_service 骨架（建表、课程生成、树 API）
2. M2 课文闭环（前测→详略→生成→后练→状态机，含 R7 落库）
3. M3 前端 learn_goals 页（目标列表+树/大纲+课文工作台）
4. M4 打通与外围（提取确认、模块考、成绩历史、重生成、扩展、AI 问答）
5. M5 全量测试+CodeReview+验收
