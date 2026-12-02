# 2026-11-23 Sitor 借鉴轮 Phase 0：逐笔生长动画纪律 + 汉字逐笔写标题

## 背景（业务语言）

实弹调研 sitor.cc 白板课后，用户裁定「做到一样的效果」，按 Phase 0-3 方案开工。
Phase 0 是最低成本的两块：让白板画面"被写出来而不是闪现"，让标题像老师写黑板字
一样一笔一笔出现。零新渲染引擎、零协议变更。

## 改动清单

### 1. 逐笔书写纪律（提示词层，零代码逻辑）
- `server/services/board_explainer.py`：`build_stage_prompt` 新增第 7 条
  `_STROKE_ANIM_RULE`——本步新出现的每条 path/line 带 `pathLength="1"` + 共享类，
  CSS `stroke-dashoffset` transition，收步时 `querySelectorAll` 批量置 0 逐条显现，
  transitionDelay 错开 100~200ms 模拟运笔；禁止图形整块闪现。
- 写法刻意选类选择器批量操作（DOM 引用闸明文允许），不碰校验器。
- 只进原理图链；微课 explain 共享常量不动（单链实弹验证后再评估扩面）。

### 2. 汉字逐笔写标题（数据端点 + 宿主注入 + 渲染器）
- 数据：hanzi-writer-data@2.0.1（npm pack，9575 个单字 JSON，900x900 viewBox）
  落盘 `server/data/glyphs/`（.gitignore 排除，工具产物不入库）。
- `server/services/board_glyphs.py`（新）：按字符惰性读盘+常驻缓存；单字符闸
  天然堵路径穿越；≤20 字上限；miss 也记空防重读；缓存容量闸 20000 防任意码位
  驱动无界增长（评审 m-5）。
- `server/routes_board.py`：`GET /api/board/glyphs?text=`（require_auth，[:40] 双保险）。
- `server/static/js/tb_glyphs.js`（新）：宿主取数模块 `TBGlyphs.build(title)`——
  标题字符集 fetch 笔画，打包成注入 srcdoc 的 `<script>` 串（`window.__GLYPHS` 数据 +
  ~20 行 `__hw` dashoffset 逐笔渲染器，不要 hanzi-writer 全库引擎）。恒 resolve
  永不 reject，永不阻塞舞台挂载；只缓存成功结果（评审 m-4）；容器无高度时
  补 1em 占位防塌缩（评审 m-6）。
- 舞台 iframe 是 `srcdoc + sandbox="allow-scripts"`（无 same-origin），iframe 内
  不可 fetch 同源——所以笔画只能宿主取好注入，这是本设计的硬约束。
- `server/templates/pages/teacher_board.html`：`simDoc(html, extra)` 增注入参数；
  `renderStage` 的 iframe 挂载改为 build resolve 后异步执行，续体带
  `alive()` SPA 令牌闸 + `lastCanvas` 过期丢弃（评审 M-1/W-2，BoardSpaGuardTest
  同口径立法）；非 ready 分支无条件清 lastCanvas。
- `server/templates/pages/learn_goals.html`：`visSimDoc(html, extra)` 同款；
  `visPrinciple` 先 build 再设 srcdoc，字符集按**生成标题** `c.title`（画布 T 原文）
  取，非规划标题（评审 W-3，否则课文页逐笔静默失效）。
- `build_stage_prompt` 新增第 8 条 `_GLYPH_TITLE_RULE`：教 LLM 消费 `window.__hw`
  ——主标题每字一个 `class="tl"` 空容器，querySelectorAll 按序调
  `__hw(el, T[k], k*0.5)`，返回 false 才降级 textContent；T 与 title 字段逐字一致。
  消费契约与 tb_glyphs.js 头注同口径，改一边必改另一边。

### 3. 测试
- `server/tests/test_xz_teacher_board.py`（LessonAssetsTest）：
  - stage_prompt 断言补齐（dashoffset/pathLength/querySelectorAll/__hw/class="tl"）；
  - `test_board_glyphs_route`：鉴权 401、glyphs 形状、穿越字符静默跳过、上限
    （结构性断言，不依赖 gitignore 的数据文件，新克隆不红——评审 m-7）；
  - `test_board_glyphs_data_present`（skipUnless 数据在位）：常用字笔画 SVG path、
    20 字截断边界实生效、服务层空入参/英文标点回空；
  - `test_glyph_host_wiring_contract`：宿主异步续体必须含 alive() 闸、课文页必须
    按 c.title 取笔画（静态契约防回归）。
- 全量 `test_xz_teacher_board.py + test_board_explainer.py`：292 passed。

## 评审

CodeReview 子代理 1 轮：安全面 PASS（穿越堵死、注入转义无缺口、协议未变）；
1 阻断（SPA 续体令牌）+ 2 警告（失效化依赖 stageFrame、课文页标题串源）+
4 建议（失败缓存、缓存无界、svg 尺寸塌缩、测试依赖 gitignore 数据）——
全部已按上述修复并回归测试通过。

## 已知限制 / 待办

- 逐笔效果依赖 LLM 按纪律产出（提示词软约束）；实弹见效与否待用户界面上验收：
  黑板课推步时图形应逐条"画"出、标题应逐笔"写"出。
- 微课宿主 pm_pages.js 本轮刻意不动（单链验证后再扩面）。
- Phase 1（ops 剧本模型逐笔渲染）、Phase 2（框选快问）、Phase 3（checkpoint 分叉）
  按 todo 顺序继续。

## 验收步骤（用户界面操作）

1. 老师端开黑板课 → 等原理图资产 ready → 舞台挂载时标题应一笔一笔写出；
2. 推步（讲课推进）→ 每步新图形应逐条显现而非整块闪现；
3. 学生端课文页原理图卡 → 打开同样有逐笔标题。
