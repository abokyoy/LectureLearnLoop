# 开发日志 2026-11-23 · Sitor 借鉴轮 Phase 1：原理图 ops 剧本轨（生成从「审整页 HTML」改「审纯数据剧本」）

> 用户裁定：「按这个方案拆子任务开工」。Phase 1 目标——原理图生成不再让 LLM 写整页
> HTML/JS 舞台（旧 canvas 轨三连拒、烧重试、DOM 闸误伤），改为 LLM 只写**纯数据动作
> 剧本（ops）**，逐笔动画由我们手写的固定渲染器保证。

## 一、业务变更（业务语言）

- 老师开课后自动生成的「原理图」，产物形态从一整页动画网页改为一份**分步板书剧本**：
  标题 + 5~8 步口播（caption/narration）+ 一串原子绘画动作（写字、画线、画路径、画
  椭圆、写公式、擦除）。老师照常逐边讲，板书照常逐边画，观感与 Phase 0 的逐笔纪律一致。
- 黑板页（teacher_board）与课文页（learn_goals）的舞台 iframe **按数据形状自动分流**：
  产物带 ops 就用固定渲染器画，不带就走旧整页 HTML。存量旧原理图产物零迁移、照常可用；
  开关（`lesson_assets._PRINCIPLE_STYLE`）改回 "canvas" 即整体回退，回退能力有专项测试锁定。
- 投屏、推步（board_anim_step）、切图（board_show_asset）、擦板保台、微课归档镜像等
  既有老师操作链路全部不变（协议消费口径一致）。

## 二、技术实现

| 文件 | 内容 |
|------|------|
| `server/services/board_ops.py`（新） | ops 契约 + 服务端校验。六型动作 text/line/path/ellipse/math/erase；坐标空间 viewBox 0 0 1000 600；id 字母开头 ≤16 位全局唯一；steps 3~8、ops 3~160、每步 ≤40；总 JSON ≤30000 字。**清洗 vs 拒绝分型**：坐标越界夹边、坏颜色丢默认、文本截断、控制字符剥离——不烧重试；id 非法/重复、step 越界、d 非法字符、erase 后向引用等结构性错误抛 ValueError（拒因回灌重试链）。erase 只能擦本步或之前步已画出的动作（引用完整性硬拒，回退重放的正确性依赖此不变量）。 |
| `server/static/js/tb_ops.js`（新） | `TBOps.doc(anim)` 生成自包含 HTML 舞台文档：剧本数据内联 + 人写的确定性渲染器。逐笔= pathLength 1 + dashoffset transition（目标步内 120ms 错峰，途经步瞬时补齐）；文字/公式淡入；erase 淡出；回退/跳级=清空按列表序重放；标题逐字接 Phase 0 的 `window.__hw` 笔画链；`</script>` 截断防注入（`<`→`\u003c`）。mc-step 推步协议原样消费，宿主三份链零改动。 |
| `server/services/board_explainer.py` | 新增 `build_ops_prompt`：8 条剧本纪律，字段/范围/上限描述与 board_ops 闸严格一致（提示词 ⊆ 闸，防模型按提示写却被闸拒白烧重试）。 |
| `server/services/lesson_assets.py` | `_PRINCIPLE_STYLE="ops"` 灰度开关；`_gen_prompt`/`_gen_row` 按开关分流：ops 轨走 `BO.validate`，payload={title,steps,ops,style:"ops",note:""}；**DOM 闸/JS 语法闸在 ops 轨整体退役**（页面 JS 是人写的，不是模型写的）。 |
| `server/services/lecture_board.py` | `project_asset` 透传 ops 键进 anim；`_anim_pub` 对 ops deepcopy（内层可变纪律同 steps）。 |
| `server/templates/pages/teacher_board.html`、`learn_goals.html` | head 引 tb_ops.js；舞台 srcHtml/stageHtml 按 `ops 非空 && window.TBOps` 分流（与开关无关，存量产物天然走旧轨）。 |

## 三、测试与评审

- 假 LLM 双轨分发：测试桩按 scene（黑板板书剧本/黑板原理图舞台）返回对应形状；
  计数与回灌断言并轨（`_npr`/`_prGen`）；reject 回灌用例改用 ops 型真实拒因（erase
  后向引用）驱动。
- 新增 `BoardOpsContractTest`（7 例）：normalize 形状、清洗分型（夹边/丢色/截断）、
  14 个结构性拒绝用例（带 ops[i]/id 定位断言）、erase 引用完整性（自擦/后向引用/
  列表序权威）、build_ops_prompt 与闸一致性、宿主分流静态接线、_anim_pub ops 隔离。
- 新增 `test_canvas_switch_falls_back_legacy_track`：开关改回 canvas 整链走旧轨
  （场景、校验、payload、投屏快照全旧口径），证明灰度开关真实可回退。
- CodeReview 子代理评审：无阻断；1 警告 W-1——ops 轨拒因回灌块仍附带 canvas 轨的
  DOM 字面量禁令，JS 术语会诱导弱模型往 JSON 字段塞代码片段。已修复：禁令仅对
  非 ops 轨注入，测试断言同步双轨口径。
- 结果：`test_xz_teacher_board.py + test_board_explainer.py` 全量 **300 passed**；
  tb_ops.js node probe（vm 语法/注入截断/simDoc 注入位）ALL PASS。

## 四、已知限制 / 待办

- 微课链（pm_pages.js 宿主）刻意不动，仍走旧 canvas/explain 轨。
- ops 轨暂无逐字音画同步（Phase 4，视 TTS 选型再议）。
- Phase 2（框选快问）、Phase 3（checkpoint 分叉）按方案继续推进。
