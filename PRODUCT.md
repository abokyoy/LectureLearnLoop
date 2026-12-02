# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

同一套 Flask/Jinja 服务端渲染的 Web 界面，运行于浏览器与 Electron 桌面壳（desktop/renderer）中；小智语音设备的黑板课堂界面（teacher_board）同为 web 渲染。设计范围覆盖用户能看到的所有界面：Web 页面、SPA、桌面端窗口、桌宠、黑板课堂、移动端核心功能页。

## Stack

Flask + Jinja2 服务端渲染；Tailwind CSS 预编译（frontend/tailwind.config.js → server/static/css/cl.css，不依赖 CDN）；jQuery 3.7.1 + 原生 Fetch（static/js/api.js 统一封装）；jsTree 文件树；KaTeX 本地化公式渲染；Electron 桌面壳。既有技术栈保留，渐进改良，不引入新的重量级前端框架。

## Users

主用户：项目所有者本人，个人学习场景（资料提取、AI 课程学习、练习、记忆管理）。
[推测] 未来可能对外发布给其他学习者使用（用户确认"可能对外发布"），因此界面需具备产品级品质与低理解门槛，不假设使用者了解内部实现。

## Product Purpose

LectureLearnLoop（柯基学习小助手）是 AI 驱动的个人学习系统，核心是"学-练-记"闭环：
1. 学：从文本/音频/PDF 资料借助 LLM 提取知识点、生成 AI 课程与板书课（黑板课堂、微课讲解）
2. 练：基于知识点与错题生成练习，AI 评估答题
3. 记：间隔重复（FSRS）管理知识点与错题熟练度，脑图与学习路径可视化
成功标准：界面从"AI 模板味"提升到产品水准，用户能看到的所有界面均达到该标准。

## Positioning

本地优先、数据在自己手里（SQLite/PostgreSQL + vault Markdown 笔记）的 AI 私教式学习闭环——从资料到课程板书、从练习到间隔重复记忆全链路在一套系统内完成，而非多个割裂工具的拼凑。

## Operating Context

- 本机 Flask 服务（默认端口 9992，worktree 并行时 9993+），浏览器或 Electron 壳访问
- 桌面端：Electron 主窗口 + 桌宠窗口（VRM/精灵图）
- 语音交互：浏览器 TTS 与小小智语音设备；黑板课堂为实时上课界面（板书逐句上板、口播、擦黑板结课）
- 资料入口：PDF/图片 OCR 导入、网课音频转写、知识库管理
- 开发验证：logs/debug_trace.jsonl 统一调试日志 + 截图识图反馈闭环（browser-use）

## Capabilities and Constraints

- 离线可用优先：核心资源（字体、KaTeX、Tailwind 产物、图标 sprite）全部本地化，不依赖外部 CDN
- 服务端渲染为主，前端交互经 api.js 桥；不重写为 SPA 框架
- 并行开发使用 git worktree，端口错开
- 未定项：对外发布的具体形态与时间（不影响界面设计，设计按产品水准执行）

## Brand Commitments

- 界面基调（用户既有裁定，binding）：现代化 SaaS 学习软件风格——简洁、明快、轻松、略带小可爱，拒绝"后台管理系统感"（docs/原则/前端UI设计工作原则.md）
- 视觉形象：柯基（corgi）学习小助手，桌面宠物为其中一部分
- 项目定位个人/非商用，无既有法律与品牌资产约束
- 所有用户可见界面均需达到产品水准（用户确认）

## Evidence on Hand

- docs/原则/：系统架构梳理、开发工作原则、架构原则、多端架构原则、前端UI设计工作原则
- docs/业务规则/业务规则总览.md：从代码提取的业务规则
- design/：Stitch 产出的界面设计稿存档
- server/templates/{pages,components,spa}/：现有全部页面模板；desktop/renderer：桌面端界面
- 不存在的证据（未来工作禁止编造）：真实用户评价、测试数据、案例、定价、第三方背书

## Product Principles

1. 学-练-记闭环完整性优先：任何界面改动不得割裂"提取→学习→练习→记忆"的链路体验
2. 板书质量优先于生成速度：教学呈现（黑板、图示、公式）以准确与清晰为第一标准
3. 本地优先：功能与资源不依赖外部服务可用性，离线即完整
4. 克制设计：界面服务于学习专注度，动效与装饰可有可无即不加
5. 渐进精修：先审查修好已有页面、统一规范，再补新东西，不搞推翻重来

## Accessibility & Inclusion

无产品级的强制无障碍标准要求；若对外发布，需按主流 Web 可访问性基线（对比度、键盘可达、焦点可见）补齐。公式与板书内容需保证渲染正确性（KaTeX 本地化）。
