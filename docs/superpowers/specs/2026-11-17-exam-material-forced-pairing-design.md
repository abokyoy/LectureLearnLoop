# 题目型试卷强制配对路线（课文断粮修复）设计文档

> 状态：定稿（轮1 修 M-1~M-4；轮2 修 Blocker-1 答案区起点规则 + Major-2/3/4/5 + Minor-6~12，
> 全部规则已在事故真实材料 242 上正则回放验证：_tmp_review/_rv_answer_replay_result.txt；
> 最终轮用户三裁定 R15 双喂 / R16 存议标注 / R17 Agent自证 已落入 §2/§3.2/§3.3/§3.4/§3.5）
> 前置权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md（R1~R10）
> 触发事故：目标 #1992（语文期中试卷 13565 字）走全塞路线 A，课程结构生成见过试卷原文，
> 但课文生成 prompt 仅 694 字（只有标题+概要+薄弱点名），模型未见题干/选项/答案，
> 凭空编造字音字形分析（"驮载"讲成"驮"、"回想"编成"回/同形近字"、自造假例题），全部审错题。

---

## 1. 根因定性（已核实，证据：DB lesson 16166 toc_refs='[]'；llm_calls_20261117.jsonl
##    课文调用 prompt_length=694；结构调用 prompt_length≈14400）

- **机制盲区（主因）**：R1 路由只看字数（≤6 万字全塞 A），A 路线课文生成完全不挂资料
  （toc_refs 恒空 → `_mat_block_for_refs` 返空串）。凡课文内容必须依赖原文的素材
  （试卷真题、法条原文、病例题等），A 路线必然盲写。
- 答案区结构问题：清单摘录区间=本条目→下一条目，题目与其答案（文档尾部独立区）
  天然摘不进同一摘录段——即便改走 C 也带不上答案。

## 2. 用户裁定记录（本轮 2026-11-17，AskUserQuestion 四问全部确认）

| # | 议题 | 裁定 |
|---|------|------|
| R11 | 题目型判定 | **纯代码规则判**，不花 LLM 积分；宁可错判成 C，不可漏判试卷。口径修正：错判代价=整链切 C（清单+配对结构+对账），故阈值取保守值 |
| R12 | 覆盖对账 | **题目型强制全覆盖对账**：不论 strict/point/extend，试卷每道**题目条目**必须被某篇课文 toc_refs 覆盖（范围仅 exam 资料的清单条目，讲义条目不连坐，评审 Major-3） |
| R13 | 答案附带 | 按特征识别独立答案区，**识别不到就当无答案**；无答案时 prompt 明示"不得自编标准答案" |
| R14 | 存量处置 | 不做存量修复；机制修好后用户删除目标 #1992 重新生成 |

最终轮三裁定（2026-11-17 第二次 AskUserQuestion，方案评审定稿后用户确认）：

| # | 议题 | 裁定 |
|---|------|------|
| R15 | 结构生成喂法 | **双喂**：exam 且总字数 ≤预算时，结构 prompt 同时喂资料全文 + 编号清单配对要求（消除强制转 C 后小卷"只见条目名"的结构质量回归，推翻轮2 Minor-9 已知限制）；超预算大卷仍只喂清单（全文塞不进） |
| R16 | 答案冲突口径 | **以试卷自带答案为准**；讲解中确有异议处标注"此答案存议"，但不改判 |
| R17 | 验收方式 | Agent 自建独立测试用户跑通全链真机实弹自证后，再通知用户删 #1992 重生成验收 |

## 3. 方案（后端四文件：material_service / goal_gen_service / course_service / routes_courses，前端零改动）

### 3.1 material_service.py：两个新纯函数（公共函数注册制，归资料域）

```python
ANSWER_BLOCK_MAX = 8000   # 独立答案区截断上限（字符，课文链用）

def is_exam_material(title: str, text: str) -> bool:
    """题目型资料判定（R11，纯代码，短路求值控开销，评审 Minor-11）。
    命中任一即 True：
    ① 标题含 试卷|试题|考试|测验|exam|midterm|final（大小写不敏感）；
    ② 正文分值标注密度 re.findall(r'[（(]\\s*\\d+\\s*分\\s*[）)]', text[:40000]) ≥ 8；
    ③ 正文 "N.答案" 样式 re.findall(r'\\d+\\s*[.．]\\s*答案', text[:40000]) ≥ 5
      （轮2 新增：真卷 OCR 掉括号时②失效，③兜底；事故材料实测②=39 处命中、
       ①标题不含"试卷"未命中——证明②③不可省）。"""

def find_answer_block(text: str) -> str:
    """独立答案区识别（R13；轮2 Blocker-1 修正版，真卷答案页眉逐页重复，
    "取最后一次"会只剩最后一页 643 字——已实测证伪并废弃）。规则：
    - 区标题级特征正则（字符间允许空白，容忍 OCR 碎裂，Minor-8）：
      (参\\s*考\\s*答\\s*案|答\\s*案\\s*及\\s*评\\s*分|答\\s*案\\s*与\\s*评\\s*分|
       试\\s*题\\s*答\\s*案|试\\s*卷\\s*答\\s*案)；
    - 取 **≥50% 位置上的首次命中** 为起点（挡卷首说明文字"试题答案一律填涂
      在答题纸上"类误命中——事故材料 hit@2.9% 即此场景）；
    - 护栏：起点后 400 字内必须出现 r'\\d+\\s*[.．]\\s*答案|答案示例' 样式，
      否则返空串（当无答案，安全侧）；
    - 截取 text[pos : pos+ANSWER_BLOCK_MAX]。
    真卷 242 回放：pos=11042（81.4%）、2523 字、含第 1~25 题答案+作文评分标准，
    护栏通过；旧"取最后"规则同卷只剩 643 字（丢弃）。"""
```

### 3.2 goal_gen_service.py `_run`：路由与对账条件扩展

```python
exam = any(mats.is_exam_material(m["title"], m["text_md"]) for m in mdicts)
total = sum(len(m["text_md"]) for m in mdicts)
route = "C" if mdicts and (exam or total > budget) else "A"
...
# R15 双喂：A 路线照旧全文；C 路线且 exam 且 ≤预算 → 全文与清单一并喂结构
material_text = ""
if mdicts and (route == "A" or (exam and total <= budget)):
    material_text = "\n\n".join(f"【{m['title']}】\n{m['text_md']}" for m in mdicts)
# generate_course_structure(material_text=…, toc_pool=toc_pool or None) 两者可共存，
# 共存分支在 course_service._build_structure_prompt 实现（见 3.4）
if route == "C" and (p["focus_mode"] == "strict" or exam):   # R12：题目型不分档位
    try:
        gap_pool = [e for e in toc_pool if 所属资料为 exam] if exam else toc_pool
        # 评审 Major-3：exam 强制对账范围只圈试卷条目，讲义条目不连坐；
        # 对账/续生成/_persist gaps 全部用 gap_pool 口径
        ...既有 _audit_gaps + 2 轮续生成链复用，覆盖判定按 gap_pool...
        # 熔断（轮2 Major-4 限档）：仅当「非 strict 档 + exam 强制对账」且
        # gap_pool 未覆盖数 > AUDIT_CAP(=EXT_MODULE_MAX*LESSON_MAX*AUDIT_ROUNDS=32，
        # 即 2 轮续生成的理论承载上限) 时，跳过自动续生成直接落 coverage_gap；
        # strict 档完整维持 R8 两轮口径不变
    except cr.InsufficientCreditsError:
        raise                      # 402 语义不变，绝不吞
    except Exception as e:         # 评审 Minor-10：降级面扩到 provider 裸异常
        if p["focus_mode"] == "strict":
            raise                  # strict 维持现口径（整任务失败不落脏）
        gaps = 当前未覆盖清单      # point/extend+exam：structure 保留、gaps 照落、
        log.log("course", "exam_audit_degraded", "warn", {...})   # 任务照常成功
```

- debug 日志 `goal_gen_task` 追加 `exam` 标志；
- R5 口径更新：题目型小资料也触发清单懒提取（+积分，配对路线固有成本）；
- 混合资料任一为试卷 → 整目标 route C；对账范围见 gap_pool（Major-3）。

### 3.3 routes_courses.py `_mat_block_for_refs`：答案区附带（轮2 Major-2/5 修正版）

**核心口径：非 exam 资料的函数输出与现状逐字节一致（不截、不重排）；
一切预算逻辑只在"存在 exam 答案区"时激活。** 逐份资料判定（M-3 轮1 保留）。

```python
def _mat_block_for_refs(refs, user_id, budget=0):
    parts = 现逻辑拼装（【资料·条目n】摘录…，顺序与格式零改动）
    exam_notes, answer_secs = [], []   # 逐份：is_exam → find_answer_block
    if budget > 0:          # 题包链（_pretest_source / moduleexam 调用时传 budget=6000）
        if answer_secs:
            ans = 答案区截断 ≤ min(ANSWER_BLOCK_MAX, 2500)   # Major-2：不挤爆题干
            head = 【参考答案区（题目答案以此区为准；answer_index 必须与此区一致，
                     区内查不到答案的题以题干原文为准，不得自编）】+ ans
            return head + ("\n\n".join(parts))[:budget - len(head)]
        return "\n\n".join(parts)      # 无答案区 → 与现状逐字节一致（调用方 [:6000] 不变）
    block = "\n\n".join(parts)         # 课文链（budget=0，默认）
    if answer_secs:
        room = max(0, 12000 - len(block) - 标签开销)
        ans 截断至 max(min(len(ans), room), 1000)   # 剩余预算内附，最低保 1000 字
        if room < 1000: block 按条目顺序截尾让位     # 极端情形挤条目（Major-5 写死）
        block += 【资料「题名」·参考答案区（讲解结论必须与此区一致；区内找不到
                  某题答案时以题干原文为准，不得为该题自编答案）】+ ans
    elif 有 exam 资料但全部无答案区:
        block += 【说明：本试卷资料未识别到参考答案区，讲解与命题以题目原文为准，
                  不得自编标准答案】
    return block
```

- 课文链三个调用点不传 budget（默认 0）行为如上；`_pretest_source` 与
  moduleexam 组装两处改为 `budget=6000` 并去掉外层 `[:6000]`（预算内化，Minor-6：
  2500 直接写常量不再 min(8000,3000) 误导表述）。
- 题包链无三档契约槽位是既有事实，标注文案已带"answer_index 须与答案区一致"
  硬约束（Minor-7 半修）；答案冲突口径（R16）写进两处标注文案：**以卷面答案为准，
  确有异议处标注"此答案存议"，不改判**，其余记已知限制。

### 3.4 course_service.py `_build_structure_prompt`：双喂共存分支（R15）

```python
if toc_pool and material_text:      # R15：exam 小卷强制 C，但原文仍在预算内
    # 资料原文块（措辞与 A 路线一致）+ 编号清单块 + 配对要求，三档契约随附；
    # "资料原文因体量过大未附"句式在共存分支禁出现（否则与事实矛盾）
    shape_lesson = …含 toc_refs…
elif toc_pool: …既有配对分支不变…
elif material_text: …既有全塞分支不变…
```

- `generate_course_structure` 签名与校验链不动（material_text/toc_pool 本就可共存，
  ref_valid 仍由 toc_pool 推导）；普通讲义/超预算大卷行为逐字不变。

### 3.5 不改的部分与已知限制

- 三档 FOCUS_CONTRACT、结构/课文 prompt 模板本体、_TOC_PROMPT、excerpt_for_ref
  定位算法、课文重试与状态机：不动；A 路线对普通讲义行为完全不变；
- 残余盲写路径（本轮不覆盖，记掉坑）：`extend_goal` 常规扩展新课文不带 toc_refs
  （实测 INSERT 无该列默认 '[]'，评审确认）；`lesson_chat` 课内问答不挂资料；
- 已知限制：多套真题合订只附 ≥50% 首个答案区（后面的卷靠 inline 摘录兜底）；
  对账续生成追加 est 不复查 R6 时长；前端"严格档对账"横幅在 point/extend+exam
  文案错位（补齐链路功能正常）；~~小字数试卷切 C 后结构质量回归~~（已被 R15
  双喂裁定推翻，改为 §3.4 共存分支 + 对应测试断言）；
  每课文/题包 prompt 增重 ≤2500~4800 字，积分小幅上涨；
  R11 判定①对"标题不含试卷二字"的真卷不命中（实测），由②③兜底，
  若 OCR 同时丢括号又无"N.答案"样式则漏判回 A（概率极低，接受）。
- 文档同步（Minor-12）：业务规则总览 **§26.3 路由规则处**更新 R11~R13 口径
  （不是§六 provider 路由）；前置 spec §5.2/§8 处加一行"被 2026-11-17
  exam-forced-pairing R11~R13 覆盖"的指向注记。

## 4. 测试计划（全部 mock `_llm` 不烧积分；fake 按 scene 分流，复用 m3 fixtures）

1. `tests/test_material_exam_detect.py`：
   - is_exam_material：正/负样本、密度 7 vs 8 边界、③"N.答案" 5 处边界、
     标题不含"试卷"但正文像卷（复刻事故材料形态）；
   - find_answer_block：**多页答案页眉样本取 ≥50% 首命中而非最后**（锁死 Blocker-1）、
     卷首说明文字不误启、护栏不过返空、inline 答案区返空、OCR 空白碎裂、截断上限。
2. `tests/test_goal_gen_m4_exam_route.py`：
   - 小字数试卷 → route C（课文落 toc_refs；**结构 prompt 双喂：全文与清单同时出现、
     "未附"句式不出现**，R15；超预算大卷仍只喂清单）；
   - point/extend 档 + 试卷 → 强制对账（漏题续生成、仍不满落 coverage_gap）；
   - **混合目标：对账只圈试卷条目，讲义缺口不连坐**（Major-3）；
   - **非 strict 续生成抛错 → 任务成功、structure 保留、gaps 照落、warn 日志**（M-4/Minor-10）；
   - **非 strict + exam 缺口 >32 → 跳过自动续生成直接落 gaps；strict + 缺口 >32 仍跑满 2 轮**（Major-4 熔断限档）；
   - 普通讲义 <预算 → route A 零回归；积分不足 → 任务 error 语义不变。
3. `_mat_block_for_refs`：
   - exam+答案区（课文链）：标注与答案文字在、**"此答案存议"口径文案在（R16）**、
     总长 ≤12000、极端挤条目路径触达；
   - exam+无答案区：禁令文案在；
   - **题包链 budget=6000：答案区前置且 ≤2500、块总长 ≤6000、无答案区时输出与现状逐字节一致**；
   - **多条目（>8000 字）纯讲义：函数输出与现状逐字节一致**（Major-5 口径）；
   - 混合：exam 份有答案区块、讲义份零变化。
4. 回归：test_goal_gen_m2 / m3、course 全量 pytest。
5. 真机实弹：重启服务→API 全流程重放试卷目标生成（point 档复刻 #1992 场景）→
   抽查"字音字形"新课文：讲解与真卷第 2 题题干/选项/答案 D 一致、无自编例题；
   debug_trace.jsonl 核对 route/exam/对账/降级节点。

## 5. 交付与文档

- 方案评审 2 轮已用满（轮1 GeneralPurpose、轮2 GeneralPurpose+真卷回放）；
  轮2 各项已按上列编号落实到 §3/§4；
- 实现完成后 CodeReview 子代理评审代码（≤3 轮）；
- 业务规则总览 §26.3、前置 spec 指向注记、开发日志、掉坑笔记（含断粮根因、
  extend_goal 残余路径、多页眉答案区识别陷阱）。
