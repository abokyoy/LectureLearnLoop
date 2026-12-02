# 2026-11-23 · Sitor 借鉴轮 Phase 3：检查点分叉（checkpoint）

## 业务变更（用户语言）

- AI 老师用 ops 剧本生成原理图时，可以在**关键步插入一道单选题**（全剧最多 3 个），像真老师讲到节骨眼处停下来考学生。
- 学生端：舞台推进到带检查点的步时，画面下方出现「随堂检查」题卡（题面 + 2~4 个选项按钮）。学生**屏幕点选**作答，一人一次；重复作答会被拒绝（防止反复试错套答案）。
- 答对：画面自动补一段「总结/对钩」分支板书；答错：画面自动补一段「纠错提示」分支板书——都是剧本里预画好的动作，逐笔动画写出，不弹答案、不刷新画面。
- 老师端：`board_anim_step` 工具返回会告诉老师「本步有检查点，只念题、不公布答案，等学生选完再推下一步」；推进到下一步时上报「[检查点结果] 学生答对/答错了」，答错还会提示老师照着纠错板书换个例子再强调。
- 判分权威全在服务端：正确答案索引（answer）**永不进前端**——快照、题卡 DOM、舞台 iframe 文档串里都没有它；学生点完选项才随结果下发正确索引，供题卡高亮。
- 换投屏/新一轮课 = 判分记录清零；回退再前进、页面刷新、iframe 重挂，已答分支板书都会自动补画回去（幂等，不会画双份）。

## 技术实现

| 文件 | 改动 |
|------|------|
| `server/services/board_ops.py` | checkpoint 契约闸：常量组 `MAX_CK=3 / CK_Q_MIN~MAX=5~60 / CK_OPT=2~4 项各≤30 字 / CK_BRANCH_MAX=10`；`_validate_checkpoint`（题/选项/answer 索引，bool 拒）+ `_validate_branch`（分支五型**禁 erase**、id 与主线**同一 seen 集全局去重**、data 走同一清洗闸）；validate 内 ck_pending 两段式集成——分支延后到主线 ops 建好 seen 后再验 |
| `server/services/board_explainer.py` | `build_ops_prompt` 契约 JSON 加 checkpoint 形状 + 第 9 条纪律（≤3 个、只考本步核心概念、答案必须能从板上推出、answer 只在后台判分绝不写进屏上动作） |
| `server/services/lecture_board.py` | `_anim_pub` 防漏：剥离集加 `ck_ans`，每个 `steps[].checkpoint` **pop("answer")**，已答步附 `done/correct`（反馈状态≠答案）；`project_asset` 投屏新建 `ck_ans={}`；新增 `checkpoint_answer(uid, step, choice)` 判分公开出口（持锁比 answer、写 ck_ans、rev+1，重复答/越界/无检查点各分型拒）；`board_anim_step` 回文两段：`[本步检查点]`（念题不公布答案）与 `[检查点结果]`（上一步对错 + 顺势补讲指导） |
| `server/routes_board.py` | 新增 `POST /api/board/checkpoint`：step/choice int 闸（bool 拒）、reason→学生可读拒因映射（「这道检查点已经答过了」等），零 LLM 零扣分 |
| `server/static/js/tb_ops.js` | `ckModel` 内联：只取 `right_ops/wrong_ops` 画法数据（**源码级立法：整个文件不含 answer 字样**）；消息监听加 `mc-branch {s,w}` → 逐条 run 分支动作（120ms 错峰逐笔），run 的 id 存在即跳过天然幂等防重发重画 |
| `server/templates/pages/teacher_board.html` | 题卡放**宿主层** `#tb-ck`（沙箱 iframe 不交互回传，答案不进 iframe）：`ckRender` 快照驱动渲染（ckSig 签名防重建闪动，在飞/结果态不被 paint 抹掉）、`ckAnswer` 点选→POST 判分→就地高亮正确项/划线错选项、`stageBranch` 向 iframe 发 mc-branch；iframe `onload` 补发 `lastBranch`、已答步每次 paint 重发分支（治 goto 回退清空 SVG 后分支丢失）；换投屏清旧分支引用（评审 W 采纳） |

## 测试与评审

- 新增 5 个测试类 28 用例：`BoardCheckpointWiringTest`（静态接线：题卡 DOM/路由接线/mc-branch/tb_ops.js 全文无 answer/服务层防漏标记/重挂清引顺序）、`BoardCheckpointOpsTest`（normalize 形状、题短/选项数/answer 越界与 bool/分支超限/分支 erase/id 撞主线与互撞/ck 超 3 个/分支 data 夹边、prompt lockstep）、`CheckpointAnimPubGuardTest`（answer 剥离、done/correct 下发、深拷隔离、旧 canvas 轨兼容）、`CheckpointAnswerFlowTest`（判分对错/拒重答/各分型闸/rev 上升/无 ck_ans 旧数据兼容/推步回文两段）、`CheckpointHttpTest`（401、类型闸、答题流、拒因文案、**端到端快照搜不到 answer**）。
- 专项 28 passed；全量回归 `tests/test_xz_teacher_board.py` **328 passed** 零红。
- CodeReview 子代理评审：**无阻断**；锁使用（checkpoint_answer 锁内无重入）、五路防漏、三重防重复作答、三向契约一致性全部通过；1 条 Minor 采纳（换投屏时 `lastBranch` 未清空会把旧剧本的已判分支补画进新 iframe——重挂判定处清引用并加静态断言防回归）；1 条备注不采（多检查点 lastBranch 只留最近一组：当前步已答时 ckRender 每轮重发已覆盖该场景）。

## 已知限制

- checkpoint 只在 ops 剧本轨生效；旧 canvas 轨原理图（模型手写整页 HTML）没有检查点能力，也不会被误伤（无 ck_ans 键自动兜空）。
- 已答步刷新页面后，题卡只显示「答对/答错」，不回显当时选了哪项、不高亮正确项（快照按防漏纪律不含正确索引）。
- 分支板书不持久化进课件归档 PNG 之外的数据层——它就是普通绘画动作，擦黑板/换投屏后随舞台一起消失，属预期。
- 检查点判分不接 LLM 主观题：只做选项索引精确匹配（方案裁定「直接选项匹配」路线，问答题留待后续）。
