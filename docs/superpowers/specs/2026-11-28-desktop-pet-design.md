# 桌面陪学宠物（VRM 卡通形象）设计方案

日期：2026-11-28　状态：已按子代理评审修订（P0×3、P1×5 全采纳）
用户已裁定：形态=软件内主形象+可拽出悬浮；端=仅 Electron 桌面版；形象=3D VRM；
交互=纯展示（不接管任何操作入口）；定制=内置形象+开放导入 .vrm。

## 1. 目标与定位

在现有 Electron 桌面客户端中新增一个"陪学宠物"：无边框、透明背景、可停靠主窗角
也可拖到桌面任意位置的 3D 卡通小人窗口。它订阅现有小智语音链路的事件，跟着课堂
做表情、动嘴、冒字幕气泡。

不做（一期）：点击宠物说话、唤醒词、网页版/手机端、Live2D、全身动捕。
不新增任何 ASR/TTS/LLM——大脑、耳朵、嗓子全部复用已有小智链路。

## 2. 现有代码事实（接线依据）

| 事实 | 出处 |
|------|------|
| 引擎事件经 `setupXzVoice` 的 `onEvent(evt)` 在主进程扇出（已有 boardSpeech、主窗 relay 两个订阅者） | desktop/main.js L441-454 |
| 事件：`{type:'emotion',emotion}`、`{type:'tts',state:'start'/'stop'/'sentence'}`、`{type:'stt'}`、`{type:'barge'}`（老师被打断时**没有** tts stop，必须单独接）；sentence 由 mic 帧驱动，麦停则停更 → 气泡要本地超时兜底 | desktop/xz_voice.js L346-602 |
| emotion 是云端 `llm.emotion` 原样字符串，可能带 emoji 前缀/逗号多值 → 映射前需清洗 | desktop/xz_socket.js L178 |
| 下行音频帧 `{pcm: Buffer(Int16LE), rate}`（rate 由 hello 协商，常见 24k，60ms 帧 ≈2.9KB ≈48KB/s）经 `windowOps.send('play',…)`，resume 补播会一次倾泻 ≤100 帧 → 音量平滑必须按时间衰减而非按帧计数 | desktop/xz_voice.js L310/461/587 |
| **现成 `frameRms()`** 已导出（返回 0..32767，用前 /32767） | desktop/xz_voice.js L70-75/L832 |
| 现有日志旁路是 `fs.appendFileSync` 同步写盘 → 宠物事件**禁止**逐帧落盘 | desktop/main.js L450-453 |
| 悬浮子窗先例（注意它是**不透明**窗）；overlay 拖拽用 CSS app-region（逐帧 IPC 拖有拖影教训） | desktop/main.js L115-187 |
| notePicker 有 `parent: mainWindow` 先例；Win32 owned 窗口自动跟随 owner 移动 → 停靠免逐帧 setPosition | desktop/main.js L303 |
| preload 全窗口共享（含远程主窗）→ 任何测试钩子必须 主进程 gate(env + sender=pet窗) 双闸 | desktop/preload.js |
| 无单实例锁；双开由小智互顶熔断兜底 | desktop/xz_voice.js L424-439 |
| 客户机存在无头/远程桌面会话（WebGL/透明渲染可能失效） | desktop/main.js L464-465 注释 |
| 打包是**逐文件白名单**（require/import 闸门扫不到 importmap/静态 ESM import） | server/tests/p7_package.ps1 L17-56 |

## 3. 架构

```
小智云 ─WebSocket→ xz_socket.js → xz_voice.js（引擎，不动）
                                     │ onEvent / windowOps.send（既有扇出点各加 1 行旁路）
                                     ▼
                       desktop/pet_bridge.js（新增，主进程模块）
                       ├─ 宠物窗生命周期（parent 停靠 / 拖出转悬浮 / 位置记忆原子写）
                       ├─ 情绪词清洗+映射（纯函数）；frameRms 复用（旁路算音量）
                       ├─ pet:// 协议（注册于 app.whenReady 之前）
                       │    pet://local/pet_vendor/* → desktop 静态资源（单 host，同源免 CORS）
                       │    pet://local/models/*     → userData/pets/*.vrm（渲染层 fetch）
                       └─ 形象库：导入校验(GLB/VRM0-zip)、原子写 pet_config.json
                                     │ pet:* IPC（只传小消息）
                                     ▼
                       desktop/pet.html + pet_render.js（渲染进程，pet://local 页）
                       vendor ESM：three + GLTFLoader + fflate + @pixiv/three-vrm
                       ├─ 加载三件套：VRMUtils.rotateVRM0 → combineMorphs/combineSkeletons
                       │  → 每帧 vrm.update(dt)（缺一个就背对镜头/表情弹簧全失效）
                       ├─ 表情：标准 preset 白名单 + 能力探测（缺就静默跳过，永不抛错）
                       ├─ 口型：优先自定义 'jawOpen'，无则回落标准 'aa'
                       └─ 待机：眨眼+呼吸；空闲 30s 降帧 ≤15fps（弱机省电）
```

### 3.1 资源加载与交付形态（P0-1/P1-4 返工结论）
- **不依赖 node_modules、不用打包器**，对齐项目 mermaid vendor 先例：
  新建 `desktop/pet_vendor/`，提交以下 ESM 文件（开发期从 npm 包拷入一次）：
  `three.module.js`、`three.core.js`（r171+ 拆了相对 import，两件都要）、
  `GLTFLoader.js` 及其相对依赖（`libs/meshopt_decoder.module.js`、
  `utils/BufferGeometryUtils.js`，以实际 import 链为准拷全）、
  `three-vrm.module.min.js`（v3 已把 6 个 @pixiv 子包打进单文件，只裸 import "three"）、
  `fflate.module.js`（解 VRM0 zip 容器，VRoid 默认导出就是 zip 封装，不能拒收）。
- pet.html 用 `<script type="importmap">` 把裸名 `three`、`@pixiv/three-vrm`、
  `fflate` 映射到 `pet://local/pet_vendor/…`。**页面必须走 pet:// 而不是 file://**：
  file:// 的 ESM 取源是 opaque origin，Chromium 按 CORS 直接拒绝（硬阻断）；
  pet:// 以 `registerSchemesAsPrivileged`（standard/secure/supportFetchAPI/
  corsSupported/stream）注册于 **app.whenReady 之前**，同时兼作模型下载通道。
  禁用 `--allow-file-access-from-files`（主窗是远程页，等同开放本机文件读取）。
- 打包：`p7_package.ps1` 白名单追加 pet_bridge.js/pet.html/pet_render.js/
  pet_vendor//pet_assets/，并新增 PET_VENDOR_GATE（仿现有三道闸门，vendor 缺文件
  打包时报错拦截）。

## 4. 关键设计

### 4.1 窗口形态与生命周期（P0-2 修正）
- `petWindow`：frameless、`transparent:true`、`backgroundColor:'#00000000'`、
  skipTaskbar、hasShadow:false、resizable:false，默认约 260×300。
- **停靠模式（默认）**：创建时 `parent: mainWindow`（owned 窗口自动跟随主窗移动，
  免逐帧 setPosition；显示在主窗之上，看起来就是软件内形象）。停靠态**不**设
  screen-saver 级置顶（避免盖住其它应用）。
- **拖出转悬浮**：角色区 CSS `-webkit-app-region: drag`；窗 `move` 事件中检测与
  停靠锚点距离 > 80px → `setParentWindow(null)` + `setAlwaysOnTop(true,
  'screen-saver')` 进入悬浮模式（此后 move 记位置，节流 500ms 原子写 geom；
  自家 setPosition 与 move 回环用 flag 断开）。工具条提供「回dock」按钮重新 parent。
- **生命周期（防僵尸窗）**：`window-all-closed` 判定排除 petWindow；主窗 closed
  时显式 `petWindow.destroy()` 后按原逻辑退出。双开：各进程各一只宠物（可接受），
  配置文件原子写防互踩。
- **GPU 降级**：启动读 `app.getGPUFeatureStatus()`，webgl 不可用（无头/RDP 软渲染）
  → 不创建 3D 宠物，日志记一条并退化为隐藏（黑块误判比没有宠物更糟）；
  空闲（>30s 无事件或主窗 minimize）渲染循环降到 ≤15fps。
- **透明+WebGL 黑矩形真机门**（二轮复审警示：该问题恰发生在 WebGL 正常的机器，
  GPU 合成下 transparent 窗的 canvas 可能出黑矩形；仓库无透明窗先例）：实现后
  本机必验“透明区真透明”（截屏叠色对比）；若黑矩形 → 候选解依次为
  窗级 `setBackgroundMaterial('acrylic'/'acrylic')` 不适用时试
  `--disable-gpu-compositing`（仅当宠物窗存在时，评估对其它窗影响后取舍）/ 降为
  不透明圆角底卡（观感差一档但功能全存）；验收以截图为准，不凭猜。
- **dock 态跟随隐藏**：Win32 owned 窗随主窗最小化自动隐藏（预期行为）；主窗
  restore 后自动可见。

### 4.2 表情/口型驱动（P1-3/P2-1 修正）
- 情绪清洗：剥非字母字符（emoji 前缀）、逗号分词取首个命中。
- `emotionToExpr`（纯函数，未识别回落 neutral，永不抛错）→ VRM **标准 preset**：
  happy/delighted/laughing/funny/sweet/kind/loving→`happy`；sad/cry/whining→`sad`；
  angry/annoyed→`angry`；surprised/shocked/amazed→`surprised`；
  embarrassed/flustered/quizzical/bewildered→`surprised`×0.5（awkward 非规范名）；
  thinking/bored/calm/relaxed→`relaxed`；其它→`neutral`。
- 每次 setValue 前探测 `expressionManager.getExpression(name)`，缺失静默跳过。
- 0.3s 缓动切换；6s 无新情绪淡回 neutral；**接 `barge` 事件**立即闭嘴收气泡。
- 口型：主进程旁路复用 `frameRms(pcm)/32767` 得 level 发 `pet:level`（每 60ms 一条
  小消息，RMS 计算 <0.05ms/帧非热点；**不写日志**）。渲染层 jawOpen（无则 `aa`）
  = level，按时间攻击(30ms)/释放(180ms)平滑——resume 补播帧爆发不会瞬间拉满。
- 气泡：`tts sentence`→头顶气泡，本地 6s 超时淡出（mic 停导致无 stop 也不赖屏）。

### 4.3 形象库与定制（P1-3 zip 修正）
- `userData/pets/<id>.vrm` + `pet_config.json {active,enabled}` + `pet_geom.json`；
  全部写盘走 `.tmp`+rename 原子替换，读失败回落默认；首启复制内置形象走
  `.part`+rename（存在且 size>0 跳过）。
- 内置形象：pixiv/three-vrm 官方示例 `VRM1_Constraint_Robot.glb`（MIT 仓库资产，
  随包附署名许可），保证开箱有效；卡片风形象由用户导入 VRoid 捏的 .vrm 替换。
- 导入：文件框选 → 头判 `glTF`(GLB) 直收；`PK\x03\x04`(VRM0 zip) 拷入后渲染层用
  fflate 解包取内层 glb 再 parse（VRoid 默认导出格式，不能拒收）；两者都不符 →
  拒收提示。上限 80MB。parse throw → 回退上一形象 + 日志。
- 模型字节经 `fetch('pet://local/models/<id>')`（与页面同 host 同源，免跨源响应头），
  零 IPC；切换时 `VRMUtils.deepDispose(旧)`。
- 悬停小工具条：形象列表切换 / 导入 / 停靠·悬浮 / 关闭宠物（工具条区域
  app-region: no-drag）。

### 4.4 安全与纪律
- preload 只加 `llPet` 最小桥（订阅事件/形象列表/导入/切换/停靠/关闭），无任何
  语音控制能力；`pet:*` 主进程 handler 一律校验 sender === petWindow.webContents
  （preload 共享给远程主窗，远程内容不得驱动宠物窗特权）。
- 零服务端改动、零新增 HTTP API、零新增运行时 npm 依赖（vendor 入库）。

## 5. 错误处理
| 场景 | 行为 |
|------|------|
| 服务器/语音未开启 | 宠物安静待机，不报错 |
| 情绪词带 emoji/多值/表外 | 清洗后回落 neutral |
| 老师被打断（无 tts stop） | 接 barge 事件立即闭嘴收气泡 |
| 模型文件损坏/非 VRM | 提示+回退上一形象 |
| 无头/远程会话 WebGL 不可用 | 不创建 3D 宠物，降级为无宠物+日志 |
| 配置文件损坏/半截 JSON | 回落默认 |
| 主窗销毁 | 显式 destroy 宠物窗，进程正常退出（防僵尸） |
| 双开 EXE | 各自一只宠物；配置原子写不互踩 |

## 6. 测试方案（P2-2 修正触达通路）
1. **node 直测** `desktop/test_pet_logic.js`：emotionToExpr（全词表/emoji/多值/
   未识别/空）、RMS 归一（复用 frameRms 口径）、模型头校验、原子写读回落。
   纯函数从 pet_bridge.js 顶部导出（不 require electron，node 可直测）。
2. **假事件注入 e2e** `desktop/pet_e2e.js`：`LL_PET_TEST=1` 启动 electron
   （--remote-debugging-port=9222 先例口径），preload `llPet.testInject` 仅在该
   env 且 sender=pet窗 时生效；CDP 选 target 按 `pet://local/pet.html` 精确匹配
   （现有 cdp_shot 正则不匹配，需自带选择）；断言读渲染层 `window.__petDebug`
   （{expr, bubble, jaw, mode}）。截图仅作辅助（透明窗 captureScreenshot 可能丢
   alpha，以数值断言为主）。
3. **真实链路**：正常上课一轮观察动嘴变表情（用户业务验收）。
4. **回归**：现有 desktop 断言脚本全量跑通；p7_package.ps1 干跑（闸门生效验证）。

## 7. 改动清单
- 新增：`desktop/pet_bridge.js`、`desktop/pet.html`、`desktop/pet_render.js`、
  `desktop/pet_vendor/`（约 5~7 个 ESM 文件，~2-3MB）、`desktop/pet_assets/`
  （内置形象+许可）、`desktop/test_pet_logic.js`、`desktop/pet_e2e.js`
- 修改（追加式）：`desktop/main.js`（+~25 行：require、whenReady 前协议注册、
  两个旁路、启动/关闭钩子）、`desktop/preload.js`（+llPet 桥）、
  `server/tests/p7_package.ps1`（白名单+PET_VENDOR_GATE）
- 不改：xz_voice.js/xz_socket.js/Flask 服务端
- 文档：开发日志登记；坑写掉坑笔记。

## 8. 已知限制（明示）
- 一期口型为音量包络级（非音素级 viseme），远看自然、特写不逐字。
- VRM 表情随模型作者画的来，VRoid 捏人默认带全套 preset，个别第三方模型缺表情
  会静默跳过（不报错也不做该表情）。
- 无头/远程桌面会话不显示宠物（WebGL 降级策略），本机正常。
