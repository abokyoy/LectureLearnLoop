# 2026-11-09 小黑板黑板五期：原理图入口（html-explainer Demo 轮）

## 任务源头（用户原文摘要）

用户给出开源项目 https://github.com/onemoh/html-explainer ，要求：先读懂它的工作原理，把实现方式在本地落地；在 AI 老师黑板页「板的上方」加一个独立入口，点击后把当前这堂课的信息做成提示词发给自家大模型，按该项目的 skills 方法论生成一张**可交互的原理讲解图**，生成成功后弹窗展示；Demo 级别先做，用户看效果后再裁定是否适合集成、如何集成进现有流程。

## 调研结论（事实来自项目 README + SKILL.md）

- html-explainer 实际产出是**带配音的 MP4 视频**（TTS 逐句配音 + 逐帧 seek 渲染 + ffmpeg 合成），不是交互网页。
- 可移植的核心方法论：**模型不生成像素，而是现写自包含 HTML/CSS 画面，交给浏览器渲染**——文字永远清晰、可复现；配套纪律：系统字体栈禁外链资源、颜色走 CSS 变量、一场景一焦点、分 3~6 步展开、交互推进。
- 与用户原话「生成这种交互的这个界面」「弹出这个界面」对表后定性：本 Demo 借画面方法论，**不搬视频链**（TTS/逐帧渲染/ffmpeg 全不引入），交付形态为自包含交互 HTML 弹窗。已向用户通报此定性。

## 业务规则（本轮新增）

1. **点击即定格素材**：点「原理图」瞬间取黑板快照进提示词——板书卡（类型/正文/〔〕锚点，≤30 张各截 120 字）+ 图卡（plot_type/标题/图上标记名）+ 老师旁白（仅 role=teacher，≤40 条）；**学生的话绝不进素材**（隐私纪律）；总素材顶 6000 字。生成期间继续上课不影响已发出的请求。
2. **空板拒收**：板上既无卡又无老师旁白 → 拒开工、不扣分，提示「先请老师开讲，再点『原理图』」。
3. **在飞去重防双扣分**：同一用户已有 generating 作业 → 直接复用返回（并发双击、关页重开都只扣一次）；「查在飞+挂新作业」在同一次持锁临界区内完成（评审 Major-1 修复）。
4. **产物校验复用微课 interactive 口径**：validate_scene_content 解析 {title, narration, html}，html 非空且 ≤12000 字；外链只警告不拦截（安全边界在渲染端 iframe sandbox="allow-scripts"，与 tb-stage/微课实验页同口径）。
5. **计费走显式 uid 链**：后台线程无 Flask 请求上下文，call_llm_for_user(uid, prompt, scene="原理图生成", timeout=240)；失败只置终态不重发（微课纪律）。
6. **前端三态入口**：有缓存结果 → 秒开重渲染（不再请求、不再扣分）；生成中 → 开弹窗续轮询（2.5s/次，120 次封顶后提示稍后再看）；否则 → 开工新作业。失败终态不缓存，重开可直接重试。

## 实现明细

- **新增 `server/services/board_explainer.py`**（~235 行）：内存作业注册表 _JOBS + _LOCK（Demo 级不落库，GC 留最近 20 条终态）；build_prompt 素材序列化 + html-explainer 七条画面纪律 + 紧凑篇幅纪律；start() 开工/复用/拒收；后台 daemon 线程 _run → LLM → 校验 → 外链警告 → 终态；debug 日志 explain_start/explain_done 成对。
- **`server/routes_board.py`**：`POST /api/board/explain`（开工，含开工异常兜底，同 board_prep 纪律）+ `GET /api/board/explain/<job_id>`（轮询，按 uid 隔离）。
- **`server/templates/pages/teacher_board.html`**：「板·书」区头部（板上方）新增「原理图」入口按钮；#tb-explain-mask 弹窗（max-w-5xl h-[86vh]）内 sandboxed iframe srcdoc 渲染；exStart/exPoll/exShow/explainEntry JS 模块；boot.retire 内 exStop 防 SPA 重入 timer 泄漏。UI 文案按模板惯例 ASCII 实体/\u 转义。
- **Tailwind 预编译**：新增类（max-w-5xl/h-[86vh] 等）需重跑 `npm run build:css` 才进 cl.css（本轮 CDP 截图发现弹窗高度塌陷即此因，重编译后恢复）。

## 质量保障

- **白盒 CodeReview 子代理两轮**：第一轮 0 Critical / 1 Major（在飞去重 check-then-act 竞态）/ 2 Minor（端点无开工兜底、失败终态误缓存）→ 全修 → 第二轮复审 PASS。
- **黑盒 pytest**：`server/tests/test_board_explainer.py` 16 用例（提示词素材纪律含学生话负例、空板拒收、状态机、在飞去重、脏输出/超长/积分不足三类失败、外链警告、跨用户隔离、HTTP 契约）全绿；回归 test_xz_teacher_board + 新文件 183 passed。
- **CDP 真 UI 取证**：`server/tests/p11_explain_cdp.py`（LLM 桩）H1 等待态 / H2 sandbox 渲染 / H3 iframe 内真点击推进+postMessage / H4 重开秒回缓存不双扣 / H5 脏输出失败反馈——**ALL PASS**，四张截图识图核对（弹窗全尺寸、中位线三步交互图、第 2 步橙色高亮、失败提示居中）。
- **9992 真链路冒烟（真 DeepSeek）**：路由指纹 401×2 通过；首跑终态 failed——实锤模型产 14421 字（html 超 12000 硬上限）且耗时 154s 贴近 180s 超时；修复=提示词加「紧凑写法、总篇幅 9000 字以内」纪律 + _LLM_TIMEOUT 180→240；复跑 **SMOKE OK**（done、html 6595 字、无外链警告、约 100s）。

## 已知限制与待办（Demo 边界）

- 作业注册表在内存：服务重启后生成中/已完成作业丢失（重开入口会重新生成，不重复扣旧账）。
- 生成耗时约 1~4 分钟（取决于模型），弹窗无进度百分比，只有等待文案与「稍后再点查看」止损。
- 单用户同时只有一个在飞作业；产物不落库，不能回看历史原理图。
- 集成裁定待用户验收：效果满意后再讨论（a）深度集成路径（备课/讲题/错题讲解哪些场景复用）（b）是否落库存档（c）篇幅/超时/风格库是否要按 html-explainer 完整方法论继续演进。

## 验收步骤（用户业务验收）

1. 桌面端进黑板页，老师开讲一段（或语音让老师讲知识点），板上有内容；
2. 点「板·书」区右上角「原理图」按钮 → 弹窗立即出现并显示等待文案；
3. 等十几秒到几分钟 → 弹窗内出现交互原理图，点画面可推进讲解步骤；
4. 关弹窗再点入口 → 秒开上次结果（不再扣分）；点「重新生成」→ 重新开工。
