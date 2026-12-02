/**
 * 桌面陪学宠物渲染引擎（pet://local 页，ESM）。
 * 方案：docs/superpowers/specs/2026-11-28-desktop-pet-design.md
 *
 * 依赖走 importmap（见 pet.html）：three / GLTFLoader / @pixiv/three-vrm / fflate。
 * 关键纪律（评审 P0/P1 落地）：
 *  - 加载三件套：rotateVRM0 → combineMorphs/Skeletons → 每帧 vrm.update(dt)，缺一个
 *    就会背对镜头 / 表情与弹簧骨全不动。
 *  - 表情 setValue 前必探测 getExpression，缺表情静默跳过，永不抛错。
 *  - 口型基线：优先自定义 'jawOpen'，无则回落标准 'aa'；按时间 attack/release 平滑，
 *    不按帧计数（resume 补播会一次倾泻多帧，按帧会把嘴瞬间拉满）。
 *  - 模型字节走 pet://local/models fetch，零 IPC；切换 deepDispose 旧模型放显存。
 *  - 透明窗截图易丢 alpha，渲染层留 window.__petDebug 数值态供 CDP 断言。
 */
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRM, VRMUtils, VRMLoaderPlugin, VRMUtils as _U } from '@pixiv/three-vrm';
import { VRMAnimationLoaderPlugin, createVRMAnimationHumanoidTracks } from '@pixiv/three-vrm-animation';
import { unzipSync } from 'fflate';
import { createL2DEngine } from './pet_l2d_engine.mjs';

const canvas = document.getElementById('gl');
const l2dMount = document.getElementById('l2d');
const bubbleEl = document.getElementById('bubble');
const tipEl = document.getElementById('tip');

let renderer;
try {
  renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true });
  if (!renderer.getContext()) throw new Error('no gl context');
} catch (e) {
  // WebGL 彻底不可用：提示后请求关窗，绝不留黑块宠物
  document.getElementById('tip').textContent = '这台机器显卡环境不支持 3D，宠物已关闭';
  document.getElementById('tip').classList.add('show');
  if (window.llPet && window.llPet.close) setTimeout(() => window.llPet.close(), 1500);
  window.__petDebug = { expr: 'neutral', jaw: 0, bubble: '', mode: 'dock', ready: false, model: '', level: 0, lesson: false, exprW: 0, hover: false, speaking: false, menuPin: false, bubbleX: 0, bubbleY: 0, bubbleSide: '', headX: 0, headY: 0, glFail: String(e && e.message || e) };
  throw e;
}
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
renderer.setSize(canvas.clientWidth || 260, canvas.clientHeight || 300, false);
renderer.outputColorSpace = THREE.SRGBColorSpace;
// VRM0 材质色彩口径（官方要求，否则肤色发灰）
THREE.ColorManagement.enabled = true;

const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(28, (canvas.clientWidth || 260) / (canvas.clientHeight || 300), 0.05, 20);
camera.position.set(0, 1.35, 2.0);

// 灯光：MToon 半兰伯特依赖方向光，补一盏环境光防死黑
const dir = new THREE.DirectionalLight(0xffffff, 1.35);
dir.position.set(0.4, 1.6, 1.2);
scene.add(dir);
scene.add(new THREE.AmbientLight(0xffffff, 0.75));

let vrm = null;
let prevUrl = '';
let l2d = null; // Live2D 引擎实例（非 null 时接管渲染，vrm 侧闲置）

/** model3.json 地址即 Live2D 形象（主进程 _modelUrl 对 live2d 自标后缀） */
function isL2DUrl(u) { return /\.model3\.json(\?.*)?$/i.test(u || ''); }

function destroyL2D() {
  if (!l2d) return;
  try { l2d.destroy(); } catch (e) {}
  l2d = null;
  if (l2dMount) l2dMount.style.display = 'none';
  canvas.style.display = 'block';
}
function showL2DLayer() {
  canvas.style.display = 'none';
  if (l2dMount) l2dMount.style.display = 'block';
}

/* ============================================ 渲染层状态（__petDebug 镜像） */
const S = {
  expr: 'neutral',   // 当前主表情名
  jaw: 0,            // 口型张开度 0..1
  bubble: '',        // 气泡文本
  mode: 'dock',      // dock | float
  ready: false,      // 首个形象加载完成
  model: '',         // 当前形象 url
  level: 0,          // 最近一次音量输入
  lesson: false,     // 课堂是否连接
  exprW: 0,          // 当前表情权重
  hover: false,      // 鼠标悬停在窗内（菜单显隐条件之一）
  speaking: false,   // 气泡在屏=说话中（菜单显隐条件之一）
  menuPin: false,    // 右键唤出的固定菜单（菜单显隐条件之一）
  bubbleX: 0, bubbleY: 0, bubbleSide: '', // 气泡落位（side='' 头顶正上方 / left / right）
  headX: 0, headY: 0, // 头顶投影的窗口像素坐标（CDP 断言用）
  cursorPos: '',     // 测试模式：主进程回报的真实光标位（T10 用）
  speakK: 0,         // 说话动作权重 0..1（点头/摆手强度，CDP 断言用）
  camDist: 0,        // 相机到注视点距离（推近脸部断言用）
  mood: 'neutral',   // 当前说话动作风格（=主情绪，CDP 断言用）
  moodF: 0,          // 当前点头频率参数（情绪差异断言用）
  moodSeed: 0,       // 随机重摇计数器（随机变化确定性断言用，评审 m1）
  headYaw: 0,        // 头部左右顾盼角（说话+待机都有，随机动作断言用）
  idleK: 0,          // 待机动作权重 0..1（与 speakK 互补，CDP 断言用）
  gesture: '',       // 当前待机小动作名（''=无，CDP 断言用）
  clip: '',          // 当前 VRMA 片段名（''=无，CDP 断言用）
  clipW: 0,          // 片段是否在播 0/1（融合协议断言用）
  clipDur: 0,        // 当前片段时长（秒）
  clipErr: '',       // 最近一次片段加载/播放失败原因（空=正常）
  intro: 0,          // 登场挥手已成功起播（九轮 CDP 断言用，每次 mount 归零重判）
  headH: 0, faceDist: 0, fov: 0, // 头锚定实测值（Q 版特写修复十轮断言用）
};
window.__petDebug = S;

/* 表情目标与缓动：targets[name]=期望权重，实际值向目标 exp 衰减逼近（0.3s 级） */
const targets = Object.create(null);
const current = Object.create(null);
const EMOTION_KEYS = ['happy', 'sad', 'angry', 'relaxed', 'surprised'];
let emotionExpireAt = 0;

/* 口型时间平滑 */
let jawLevel = 0;       // 目标音量
let jawCur = 0;         // 当前嘴部张开度
const JAW_ATTACK = 0.04, JAW_RELEASE = 0.16; // 秒级时间常数

/* 眨眼 */
let nextBlinkAt = performance.now() + rand(1500, 4000);
let blinkPhase = -1;    // -1=不眨；0..1 进行中
const BLINK_MS = 150;

/* 呼吸 / 待机微动（十二轮用户裁定「待机要更丰富」：底色幅度/频率上调，木桩感降低） */
const breath = { rate: 1.8, amp: 0.017 };
let idleHead = 0;

function rand(a, b) { return a + Math.random() * (b - a); }
function hasExpr(name) {
  try { return !!(vrm && vrm.expressionManager && vrm.expressionManager.getExpression(name)); }
  catch (e) { return false; }
}
function setExprTarget(name, w) { if (name) targets[name] = w; }

/* ==================================================== 形象加载与卸载 */
function disposeCurrent() {
  // VRMA 层先拆：mixer/clipState 挂在旧模型上，不重置会把死引用带进下个形象
  if (mixer) { try { mixer.stopAllAction(); } catch (e) {} mixer = null; }
  clipState = 'off'; clipName = ''; clipTime = 0; clipDur = 0; restPose = null; procFade = 1; activeClip = null;
  S.clip = ''; S.clipW = 0; S.clipDur = 0;
  // 十二轮评审 M2：切形象把上一模型的待机时序整体归零——否则旧 afterClip 会在新模型
  // 登场时炸出一个不相干的「余韵」手势，旧 limbBase/gXxxC 也会把新脸首帧表现带偏
  afterClip = false; gesture = ''; gestureT = 0; gestureAt = 0; autoClipAt = 0;
  limbBase = null;
  gShlC = gShrC = gUaLC = gUaRC = gSwayC = gNod2C = 0;
  if (!vrm) return;
  try { scene.remove(vrm.scene); } catch (e) {}
  try {
    if (VRMUtils && VRMUtils.deepDispose) VRMUtils.deepDispose(vrm.scene);
    else if (_U && _U.deepDispose) _U.deepDispose(vrm.scene);
  } catch (e) {}
  vrm = null;
}

/** 取字节 → 若 zip 容器解出内层 glb → GLTFLoader 解析成 VRM */
async function loadModel(url) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error('fetch ' + resp.status);
  let buf = new Uint8Array(await resp.arrayBuffer());
  // VRM0 常见 zip 封装（PK\x03\x04）：fflate 解包，取其中 .vrm/.glb
  if (buf[0] === 0x50 && buf[1] === 0x4b && buf[2] === 0x03 && buf[3] === 0x04) {
    const files = unzipSync(buf);
    let pick = null;
    for (const k of Object.keys(files)) {
      if (/\.(vrm|glb)$/i.test(k)) { pick = files[k]; break; }
    }
    if (!pick) throw new Error('zip 内无 glb/vrm');
    buf = pick;
  }
  const loader = new GLTFLoader();
  loader.register((parser) => new VRMLoaderPlugin(parser));
  const gltf = await loader.parseAsync(buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength), '');
  const model = gltf.userData && gltf.userData.vrm;
  if (!model) throw new Error('not a VRM');
  return model;
}

/** 加载成功后的统一装配（三件套 + 自然垂臂 + 相机取景） */
function mount(model) {
  // VRM0 需转 180°（朝向相机）；VRM1 内部 no-op
  try { VRMUtils.rotateVRM0(model); } catch (e) {}
  // 合并 morph/skeleton 降 draw call（弱机友好）
  try { VRMUtils.removeUnnecessaryVertices(model.scene); } catch (e) {}
  try { VRMUtils.removeUnnecessaryJoints(model.scene); } catch (e) {}
  try { VRMUtils.combineSkeletons(model.scene); } catch (e) {}
  applyRestPose(model);
  restPose = captureRest(model);
  scene.add(model.scene);
  vrm = model;
  frameCamera(model);
  snapLimbBase(); // 十二轮：垂臂/肩静止基准快照（新小动作写 upperArm/shoulder 需基准另加偏移）
  S.engine = 'vrm'; // 契约显式化（评审 Major-2）：初始 VRM 腿不能让 engine 停在 undefined
  S.ready = true;
  S.model = prevUrl;
  preloadClips(); // 首次装配后预热全部 VRMA（共 ~600KB，加载一次全局缓存，点击零等待）
  /* 登场招呼（2026-11-29 九轮用户实报「初始动作太人偶，像刚加载进来」）：形象装配好
     就主动挥一次手（Goodbye 素材即抬手挥，视觉上就是打招呼），打破手办站桩感；
     换形象时新脸同样再招呼。失败不补——待机自动表演会接住，不刷屏 */
  S.intro = 0;
  playClip('Goodbye').then((r) => { if (r === true) S.intro = 1; }).catch(() => {});
}

/** 把导出自带的 T-pose 压成自然垂臂（桌面宠物不能站成稻草人）；
 *  符号按 VRM 规范化骨架：上臂绕 z 内收，肘绕 x 微屈；失败保持原姿势不影响渲染 */
function applyRestPose(model) {
  try {
    const h = model.humanoid;
    if (!h || !h.getNormalizedBoneNode) return;
    const lu = h.getNormalizedBoneNode('leftUpperArm');
    const ru = h.getNormalizedBoneNode('rightUpperArm');
    if (lu) lu.rotation.z = -1.15;
    if (ru) ru.rotation.z = 1.15;
    const le = h.getNormalizedBoneNode('leftLowerArm');
    const re = h.getNormalizedBoneNode('rightLowerArm');
    if (le) le.rotation.x = -0.35;
    if (re) re.rotation.x = -0.35;
  } catch (e) { /* 骨架命名异常则维持原姿势 */ }
}

let headTopOffset = 0.15;

/* 双机位（2026-11-28 用户裁定）：平时全身机位 camHome；说话时推近脸部特写 camFace。
   tick 里按 S.speaking 在两机位间指数平滑插值，说完自动拉回。 */
const camHome = { pos: new THREE.Vector3(0, 1.35, 2.0), look: new THREE.Vector3(0, 1.2, 0) };
const camFace = { pos: new THREE.Vector3(0, 1.42, 1.1), look: new THREE.Vector3(0, 1.42, 0) };
const _camLook = new THREE.Vector3(0, 1.2, 0);

/* 头锚定取景（2026-11-29 用户裁定：Q 版大头说话特写只剩头发）：
   特写的标尺必须是「头」本身而非身高——Q 版头占身高 40~50%，旧「身高×0.42 距离 /
   头顶下 10% 身高视线」在 Q 版上全失效。现在全部特写常数用头高 headH 重新表达：
   正常比例下与旧机位数学重合（零视觉回归），Q 版自动拉远到完整大头。
   headH = 头顶到 neck 骨（骨骼级量法，不受长发/发型干扰；Q 版头骨也等比大）。
   实测参数存 headStat（按形象 url）：将来每形象手调特写的持久化入口。 */
const headStat = Object.create(null);
const _neckV = new THREE.Vector3();
function frameCamera(model) {
  try {
    const full = new THREE.Box3().setFromObject(model.scene);
    if (!isFinite(full.max.y) || full.max.y - full.min.y < 0.01) throw new Error('bad bbox');
    const height = full.max.y - full.min.y;
    let headH = height * 0.18; // 退化：量不到 neck 时按正常比例假设
    try {
      const neck = model.humanoid && model.humanoid.getRawBoneNode ? model.humanoid.getRawBoneNode('neck') : null;
      if (neck) {
        _neckV.setFromMatrixPosition(neck.matrixWorld); // setFromObject 已刷新世界矩阵
        const d = full.max.y - _neckV.y;
        if (isFinite(d) && d > height * 0.05 && d < height * 0.75) headH = d;
      }
    } catch (e) { /* 骨骼命名异常走假设值 */ }
    S.headH = Math.round(headH * 1000) / 1000;
    S.fov = camera.fov;
    headTopOffset = headH * 0.5; // 气泡头顶锚（旧=身高×0.09 ≡ 正常 headH×0.5，等变）
    const headY = full.max.y - height * 0.18; // 全身机位保持身高标尺（全身取景本就对）
    camHome.pos.set(0, headY - height * 0.02, height * 1.85);
    camHome.look.set(0, headY - height * 0.14, 0);
    // 特写视线：头顶往下 55% 头高（正常比例 ≡ 旧「头顶下 10% 身高」，等变）
    const faceY = full.max.y - headH * 0.55;
    // 距离按垂直 FOV 反解：让头高占屏幕高 86%（= 旧机位对正常比例的实际占比）
    const FACE_FRAC = 0.86;
    const faceDist = headH / (2 * FACE_FRAC * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)));
    camFace.pos.set(0, faceY, faceDist);
    camFace.look.set(0, faceY, 0);
    S.faceDist = Math.round(faceDist * 1000) / 1000;
    headStat[prevUrl] = { headH: S.headH, faceDist: S.faceDist, at: Date.now() };
    camera.position.copy(camHome.pos);
    _camLook.copy(camHome.look);
    camera.lookAt(_camLook);
  } catch (e) {
    // 降级（评审 Minor-3）：camFace 一并复位，防残留上个模型的特写机位
    S.headH = 0; S.faceDist = 0;
    headTopOffset = 0.15; // 十轮补：防残留上个模型的头锚，气泡错位（评审 Minor）
    camHome.pos.set(0, 1.35, 2.0); camHome.look.set(0, 1.2, 0);
    camFace.pos.set(0, 1.42, 1.1); camFace.look.set(0, 1.42, 0);
    camera.position.copy(camHome.pos);
    _camLook.copy(camHome.look);
    camera.lookAt(_camLook);
  }
}
/* 测试钩子：e2e 改骨骼比例后重跑取景（验 Q 版拉远），生产链路不依赖 */
window.__petFrame = { frame: frameCamera, model: () => vrm };

let _switchSeq = 0; // 切换令牌（评审 Minor-2）：并发切换时后请求者胜出，防慢加载覆盖快结果
async function switchModel(url) {
  if (!url) return;
  if (isL2DUrl(url)) { await switchToL2D(url, _switchSeq); return; }
  const seq = ++_switchSeq;
  try {
    const model = await loadModel(url);
    if (seq !== _switchSeq) return; // 已有更新的切换请求，丢弃本次结果
    destroyL2D(); // 离开 Live2D：销毁 pixi 上下文释放显存，回到 three 腿
    disposeCurrent();
    prevUrl = url;
    mount(model);
    hideTip();
  } catch (e) {
    showTip('这个形象加载不了，换个试试');
    // 回退：非当前且存在默认形象则尝试回落 pet_default.vrm
    if (url.indexOf('pet_default.vrm') === -1) {
      try {
        const fb = await loadModel('pet://local/models/pet_default.vrm');
        if (seq !== _switchSeq) return; // 回退期间又有新切换：丢弃本次回退（评审 Minor-3，与成功分支同防线）
        destroyL2D(); disposeCurrent(); prevUrl = 'pet://local/models/pet_default.vrm'; mount(fb);
      } catch (e2) { /* 连默认都失败则维持现状 */ }
    }
  }
}

/** Live2D 腿：加载失败同样回落内置 VRM 形象，不留白窗 */
async function switchToL2D(url, seqIgnored) {
  const seq = ++_switchSeq;
  try {
    if (!l2d) l2d = createL2DEngine({
      mountEl: l2dMount,
      S,
      getWant: () => ({ expr: S.expr, exprW: S.exprW, jawLevel, speaking: S.speaking, lesson: S.lesson }),
    });
    showL2DLayer();
    await l2d.load(url);
    if (seq !== _switchSeq) return;
    disposeCurrent(); // 拆旧 VRM 腿（deepDispose 放显存）
    prevUrl = url;
    S.ready = true;
    S.model = url;
    hideTip();
  } catch (e) {
    if (seq !== _switchSeq) return;
    showTip('这个 Live2D 形象加载不了，换个试试');
    destroyL2D();
    try {
      const fb = await loadModel('pet://local/models/pet_default.vrm');
      if (seq !== _switchSeq) return;
      disposeCurrent(); prevUrl = 'pet://local/models/pet_default.vrm'; mount(fb);
    } catch (e2) { /* 连默认都失败则维持现状 */ }
  }
}

/* ======================================================== 事件接入 */
/** 模式按钮文案统一入口（评审 Minor-10）：dock 态显示「悬浮」（点击目标态），init 也要刷，不能等第一次切换 */
function syncModeLabel() {
  const b = document.getElementById('btnMode');
  if (b) b.textContent = S.mode === 'dock' ? '悬浮' : '停靠';
}
if (window.llPet) {
  let _initModelReq = ''; // 双推去重标志（评审 Major-2）：loadModel 无缓存，发起过就不能再下第二遍
  window.llPet.onInit((init) => {
    // did-finish-load 与 booted 会双推 init：同址只消费第一次（不管当时加载完没完）
    if (init && init.model && init.model !== _initModelReq) {
      _initModelReq = init.model;
      prevUrl = init.model; switchModel(init.model);
    }
    if (init && init.mode) S.mode = init.mode;
    syncModeLabel();
  });
  window.llPet.onEvt((p) => handleEvt(p));
  // 监听挂好后再握手，主进程此时才推 pet:init（修 E2E 竞态：did-finish-load 早于本模块执行）
  if (window.llPet.booted) window.llPet.booted();
} else {
  // 浏览器直开（无 preload）时的兜底：不发命令也不会崩
  window.llPet = { onInit: () => {}, onEvt: () => {}, booted: () => {}, setMode: () => {}, close: () => {}, activate: () => {}, importModel: () => Promise.resolve({ ok: false }), dragMove: () => {}, resize: () => {} };
}

function handleEvt(p) {
  if (!p) return;
  if (p.kind === 'expr') {
    setMainEmotion(p.name, p.w);
  } else if (p.kind === 'bubble') {
    showBubble(p.text || '');
  } else if (p.kind === 'level') {
    jawLevel = Math.max(0, Math.min(1, Number(p.v) || 0));
    S.level = jawLevel;
  } else if (p.kind === 'silence') {
    jawLevel = 0;
  } else if (p.kind === 'barge') {
    jawLevel = 0; clearBubble();
    setMainEmotion('neutral', 0);
  } else if (p.kind === 'switch') {
    if (p.url) switchModel(p.url);
  } else if (p.kind === 'mode') {
    S.mode = p.mode || S.mode;
    syncModeLabel();
  } else if (p.kind === 'lesson') {
    S.lesson = !!p.on;
    // 十一轮复审附带 Minor：进课冻结排期，下课不会拿过期 autoClipAt 秒接全身大动作
    // （与相机拉回重叠观感毛刺）；恢复待机后重新排 8~14s 首次
    // 十二轮评审 M1/M2：在飞小动作也要掐断（包络分量按 0.12s 平滑回落无跳变），
    // 否则进课前挑中的 waveHi/doh 会把手臂举进脸部特写框，违背「静默只留呼吸眨眼顾盼」
    if (p.on) { gesture = ''; gestureT = 0; gestureAt = 0; autoClipAt = 0; afterClip = false; }
  } else if (p.kind === 'gesture') {
    // 仅测试链路（主进程 test-inject 双闸拦截，生产不会收到）：直接触发指定小动作
    if (GESTURES.indexOf(p.name) !== -1) { gesture = p.name; gestureT = 0; }
  } else if (p.kind === 'clip') {
    // 仅测试链路：直播指定 VRMA 片段（绕过随机排期），供「播完顺势接余韵」断言
    // 十二轮评审 N2：池内校验，拼错名不再污染 clipErr（与 gesture 分支对称）
    if (CLIPS.indexOf(String(p.name || '')) !== -1) playClip(p.name);
  } else if (p.kind === 'cursorPos') {
    S.cursorPos = String(p.pos || ''); // 测试模式主进程回报
  }
}

/** 主表情切换：清掉其它 EMOTION_KEYS 目标，只保留新表情（surprised×0.5 这类带权重的照设） */
function setMainEmotion(name, w) {
  for (const k of EMOTION_KEYS) targets[k] = 0;
  moodReseedAt = 0; // 情绪一切换立即重摇动作风格参数，不等下个随机周期
  if (name && name !== 'neutral') {
    targets[name] = (typeof w === 'number' && w > 0 ? Math.min(1, w) : 1);
    S.expr = name; S.exprW = targets[name];
    emotionExpireAt = performance.now() + 6000; // 6s 无新事件淡回 neutral
  } else {
    S.expr = 'neutral'; S.exprW = 0;
    emotionExpireAt = 0;
  }
}

/* 气泡 */
let bubbleTimer = 0;
function showBubble(text) {
  bubbleEl.textContent = text;
  bubbleEl.classList.add('show');
  document.body.classList.add('speaking'); // 菜单显隐：说话为真即显示
  S.speaking = true;
  S.bubble = text;
  _sideLock = '';                          // 新句子解锁落位分支重决策
  positionBubble();
  if (bubbleTimer) clearTimeout(bubbleTimer);
  bubbleTimer = setTimeout(() => { clearBubble(); }, 6000); // 本地兜底：麦停也不赖屏
}
function clearBubble() {
  bubbleEl.classList.remove('show');
  bubbleEl.textContent = '';
  document.body.classList.remove('speaking');
  S.speaking = false;
  S.bubble = '';
  S.bubbleX = 0; S.bubbleY = 0; S.bubbleSide = ''; S.headX = 0; S.headY = 0; // 镜像归零防残留（评审 Minor-3）
  if (bubbleTimer) { clearTimeout(bubbleTimer); bubbleTimer = 0; }
}

/* ---------------- 气泡定位（2026-11-28 用户裁定） ----------------
   不再固定贴窗顶遮头：取 head 骨节点世界坐标 + 头高估计 = 头顶，投影到窗口像素，
   气泡摆在头顶正上方；上方放不下则挪到侧面（哪边空放哪边），连窗宽都摆不下
   就加 .mini 缩小一档。每帧跟随（待机头部微摆时气泡跟着走），隐藏时零开销。 */
const _headV = new THREE.Vector3();
/* 尺寸测量缓存（评审 Minor-1）：同文本同窗宽结果确定，避免每帧两次强制同步重排；
   _sideLock（评审 Minor-2）：同一份文本期间锁定已选落位分支，防呼吸摆动让头顶投影
   在阈值带内振荡时气泡在「头顶/侧面」间 flip-flop；新句子（showBubble）解锁重决策。 */
let _mKey = '', _mBw = 0, _mBh = 0, _mMini = false;
let _sideLock = '';
function measureBubble(w) {
  const key = S.bubble + '|' + w;
  if (key === _mKey) return;
  bubbleEl.classList.remove('mini');
  let bw = bubbleEl.offsetWidth, bh = bubbleEl.offsetHeight, mini = false;
  if (bw > w - 8) { bubbleEl.classList.add('mini'); bw = bubbleEl.offsetWidth; bh = bubbleEl.offsetHeight; mini = true; }
  _mKey = key; _mBw = bw; _mBh = bh; _mMini = mini;
}
function headTopScreen() {
  if (l2d && l2d.ready) return l2d.headTop(); // Live2D 腿：按包围盒顶取锚点
  if (!vrm) return null;
  let head = null;
  try { head = vrm.humanoid && vrm.humanoid.getRawBoneNode('head'); } catch (e) {}
  if (!head) return null;
  try {
    head.updateWorldMatrix(true, false);
    _headV.setFromMatrixPosition(head.matrixWorld);
    _headV.y += headTopOffset;
    _headV.project(camera);
    if (!isFinite(_headV.x) || !isFinite(_headV.y)) return null;
  } catch (e) { return null; }
  const w = canvas.clientWidth || PETW(), h = canvas.clientHeight || PETH();
  return { x: (_headV.x * 0.5 + 0.5) * w, y: (-_headV.y * 0.5 + 0.5) * h, w, h };
}

function positionBubble() {
  if (!bubbleEl.classList.contains('show')) return;
  const M = 4, GAP = 8;
  const w = canvas.clientWidth || PETW(), h = canvas.clientHeight || PETH();
  measureBubble(w);
  const bw = _mBw, bh = _mBh;
  const hp = headTopScreen();
  let left, top, side = '';
  if (!hp) { left = (w - bw) / 2; top = M; S.headX = 0; S.headY = 0; } // 无骨架兜底：贴顶居中（旧行为）
  else {
    S.headX = Math.round(hp.x); S.headY = Math.round(hp.y);
    left = hp.x - bw / 2;
    top = hp.y - GAP - bh;                    // 首选：头顶正上方
    if (top < M) {                            // 上方溢出 → 挪侧面（哪边空放哪边）
      const rightRoom = w - hp.x - M, leftRoom = hp.x - M;
      if (rightRoom >= bw + GAP || rightRoom >= leftRoom) { left = hp.x + GAP; side = 'right'; }
      else { left = hp.x - GAP - bw; side = 'left'; }
      top = Math.max(M, Math.min(hp.y - bh / 2, h - M - bh));
      _sideLock = side;
    } else if (_sideLock) {                   // 同文本期间已锁侧面：头顶暂时放得下也保持，防抖动
      side = _sideLock;
      if (side === 'right') left = hp.x + GAP; else left = hp.x - GAP - bw;
      top = Math.max(M, Math.min(hp.y - bh / 2, h - M - bh));
    }
  }
  // 四边夹取兜底，保证整块气泡永远在窗内
  if (left < M) left = M;
  if (left + bw > w - M) left = w - M - bw;
  if (top < M) top = M;
  if (top + bh > h - M) top = h - M - bh;
  bubbleEl.style.left = Math.round(left) + 'px';
  bubbleEl.style.top = Math.round(top) + 'px';
  S.bubbleX = Math.round(left); S.bubbleY = Math.round(top); S.bubbleSide = side;
}
let tipTimer = 0;
function showTip(t) { tipEl.textContent = t; tipEl.classList.add('show'); if (tipTimer) clearTimeout(tipTimer); tipTimer = setTimeout(hideTip, 3200); }
function hideTip() { tipEl.classList.remove('show'); }

/* 菜单显隐（2026-11-28 用户裁定）：悬停 / 说话 / 右键固定 任一为真即显示。
   九轮已撤整窗底色（真透明+透明像素 OS 穿透）：mouseenter/leave 的触发区 =
   人物/菜单等不透明像素——用户裁定菜单只需脚部区可点，不要求整窗悬停。说话态由 showBubble/clearBubble 维护。 */
document.body.addEventListener('mouseenter', () => { document.body.classList.add('hover'); S.hover = true; });
document.body.addEventListener('mouseleave', () => {
  document.body.classList.remove('hover'); S.hover = false;
  document.body.classList.remove('menu-pin'); S.menuPin = false; // 移出窗口顺带收右键菜单
});
/* 右键唤出菜单（2026-11-28 用户裁定）：右键 toggle 固定显示，再右键或移出窗口收起 */
document.addEventListener('contextmenu', (e) => {
  e.preventDefault();
  const on = !document.body.classList.contains('menu-pin');
  document.body.classList.toggle('menu-pin', on);
  S.menuPin = on;
});

/* 角色区自绘拖动（2026-11-28）：原生 app-region:drag 整窗覆盖会吞掉全部鼠标事件
   （hover/右键菜单在人物身体区失效，仅脚底菜单条区域能命中），弃 native 拖改用
   屏幕坐标增量驱动主进程 setPosition：rAF 合帧（≤60Hz）防 IPC 风暴，主进程钳屏；
   move 事件回传 pet_bridge._onMove，复用原「停靠被拖远→转悬浮」与落位持久化逻辑。
   浮动窗旧坑「逐 mousemove 拖影」是 resize 引发（改尺寸），本处只移动不改尺寸，风险低。 */
const stageEl = document.getElementById('stage');
let dragLast = null;   // 上一次屏幕坐标 {x,y}，null=未拖
let dragAcc = null;    // 待发送增量 {dx,dy}（合帧+限频）
let dragSentAt = 0;    // 上次实发时间戳：≤30Hz 限频（评审 Major-3：降 SetWindowPos 频率压透明窗拖影风险）
function dragFlush() {
  if (!dragAcc) return;
  const t = performance.now();
  if (t - dragSentAt < 33) { requestAnimationFrame(dragFlush); return; } // 未满间隔不丢增量，下帧再试
  const a = dragAcc; dragAcc = null;
  dragSentAt = t;
  if (window.llPet.dragMove) window.llPet.dragMove(a.dx, a.dy);
}
stageEl.addEventListener('mousedown', (e) => {
  // 只认左键且落在角色区本体（按钮/气泡在 bar 里，target 不是 stage/canvas 就不拖）
  if (e.button !== 0 || (e.target !== stageEl && e.target.id !== 'gl')) return;
  dragLast = { x: e.screenX, y: e.screenY };
  try { stageEl.setPointerCapture(e.pointerId); } catch (err) {} // 拖出窗后也能收到 up/move
});
stageEl.addEventListener('mousemove', (e) => {
  if (!dragLast) return;
  if (!e.buttons) { dragLast = null; dragAcc = null; return; } // 按键已在别处松开（系统抢占/丢 up）：立即收手防粘鼠标（评审 Major-4）
  const dx = e.screenX - dragLast.x, dy = e.screenY - dragLast.y;
  if (Math.abs(dx) + Math.abs(dy) < 3) return; // 3px 防抖阈值：手抖不拖、不误于点击
  dragLast = { x: e.screenX, y: e.screenY };
  if (dragAcc) { dragAcc.dx += dx; dragAcc.dy += dy; }
  else { dragAcc = { dx, dy }; requestAnimationFrame(dragFlush); }
});
function dragEnd() {
  // 收尾前把已判定位移补发掉，不留 3~5px 尾差（评审 Nit）
  if (dragAcc && window.llPet.dragMove) window.llPet.dragMove(dragAcc.dx, dragAcc.dy);
  dragLast = null; dragAcc = null;
}
window.addEventListener('mouseup', dragEnd);
window.addEventListener('blur', dragEnd);           // 焦点被夺时窗口可能收不到 up（评审 Major-4）
stageEl.addEventListener('pointercancel', dragEnd);
stageEl.addEventListener('mouseleave', dragEnd);    // capture 失败时的收手兼底

/* 拖拽放大人物（2026-11-29 用户要求）：右下把手按住拖——右下变大、左上变小。
   用「相对按下点的屏幕坐标总位移」算倍率（非增量累加）：窗体变大后把手跟到
   新角也不会正反馈失控；等比 260:300，1~2.5 倍，主进程钳位并持久化 scale。
   放大后相机机位不变、视口变大 → 人物等比变大（canvas 铺满窗） */
const rzEl = document.getElementById('rz');
let rzState = null; // {sx, sy, base, sent}：按下屏幕坐标 + 按下时已有倍率 + 上次实发宽度
rzEl.addEventListener('mousedown', (e) => {
  if (e.button !== 0) return;
  // 以当前窗体等效倍率为基准（评审 Major-1）：已放大状态下再抓把手不会跳回 1x
  const base = Math.max(1, Math.min(2.5, (window.innerWidth || 260) / 260));
  rzState = { sx: e.screenX, sy: e.screenY, base, sent: 0 };
  try { rzEl.setPointerCapture(e.pointerId); } catch (err) {}
});
rzEl.addEventListener('mousemove', (e) => {
  if (!rzState) return;
  if (!e.buttons) { rzState = null; return; } // 按键在别处松开：收手（与拖动同防线）
  const d = (e.screenX - rzState.sx) + (e.screenY - rzState.sy); // 右下为正
  const s = Math.max(1, Math.min(2.5, rzState.base + d / 180));   // 约拖 180px 走满量程
  const w = Math.round(260 * s);
  if (Math.abs(w - rzState.sent) >= 6) {
    rzState.sent = w;
    if (window.llPet.resize) window.llPet.resize(w, Math.round(300 * s));
  }
});
function rzEnd() { rzState = null; }
window.addEventListener('mouseup', rzEnd);
window.addEventListener('blur', rzEnd);
rzEl.addEventListener('pointercancel', rzEnd);

/* 工具条 */
document.getElementById('btnImport').addEventListener('click', () => { window.llPet.importModel && window.llPet.importModel(); });
document.getElementById('btnSwitch').addEventListener('click', async () => {
  const r = await (window.llPet.list ? window.llPet.list() : Promise.resolve(null));
  if (!r || !r.models || !r.models.length) { showTip('还没有其它形象'); return; }
  // 形象库契约（九轮 Live2D 起）是 [{id,kind}] 对象数组：按 id 轮转，activate 传 id 字符串
  // （旧写法 indexOf(字符串)/传整对象会恒 -1 且 activate 收到对象，十一轮 T8 排查时实锤）
  const ids = r.models.map((m) => (m && m.id) || m);
  const idx = ids.indexOf(r.active);
  const next = r.models[(idx + 1) % r.models.length];
  await window.llPet.activate((next && next.id) || next);
});
document.getElementById('btnMode').addEventListener('click', () => {
  const to = S.mode === 'dock' ? 'float' : 'dock';
  window.llPet.setMode && window.llPet.setMode(to);
});
document.getElementById('btnClose').addEventListener('click', () => { window.llPet.close && window.llPet.close(); });
/* 炫耀一下（2026-11-29 用户裁定）：随机播一段官方 VRMA 造型动作（挥手再见/思考/鼓掌/
   惊讶/左看右看），表情仍由课堂情绪管线驱动；一次只播一个，播完自动回程序化动作。 */
document.getElementById('btnPose').addEventListener('click', () => {
  // Live2D 腿：炫耀=随机播一个模型自带动作组（motion groups）
  if (l2d && l2d.ready) {
    const g = l2d.playRandomMotion(false);
    if (!g) showTip('这个模型没带动作');
    else setMainEmotion('happy', 0.8);
    return;
  }
  if (!vrm) { showTip('形象还没加载好'); return; }
  if (clipState !== 'off') { showTip('正在表演中…'); return; }
  let i;
  do { i = (Math.random() * CLIPS.length) | 0; } while (CLIPS.length > 1 && i === lastClipIdx);
  lastClipIdx = i;
  setMainEmotion('happy', 0.8);
  playClip(CLIPS[i]).then((r) => {
    // 区分拒播原因（评审 Nit-4）：异步窗口内已在播≠加载失败，措辞不误导
    if (r === 'busy') showTip('正在表演中…');
    else if (!r) showTip('这个动作文件没加载成功');
  });
});

/* ==================================================== VRMA 片段层 */
/* 官方生态 VRMA 动作包（tk256ailab/vrm-viewer，MIT，已核 LICENSE）：造型类动作补充
   程序化层做不了的部分（手指/整臂姿态）。融合协议（与程序化层的关系）：
   - play   片段在播：tick 里 mixer.update 在 applyBody 之后跑，整颗头/臂被片段轨道
             绝对值覆盖；applyBody 同步跳过骨骼写入（防未覆盖轴残留程序值）；
             表情/口型/眨眼仍由课堂管线写（故只取 humanoid 轨道，不取表情/lookAt 轨道，
             避免与 expressionManager 双写打架）。
   - return 播完/打断：用 mount 时拍的 restPose 把所有归一化骨骼 slerp 回静止姿（片段
             可能动过 applyBody 不写的骨骼——肩/腿/手指，不停留会定格在末帧姿态）。
   - off    归位完成：程序化层接手，幅度乘 procFade 从 0 爬回 1（0.25s），无接缝跳变。
   资源只在首次 mount 后各加载一次（vrmaCache 存 VRMAnimation，模型无关，切形象不重拉）。 */
const CLIPS = ['Goodbye', 'Thinking', 'Clapping', 'Surprised', 'LookAround',
  // 十二轮（用户裁定「池子越大越好」）：同仓库同 MIT 授权新增 6 段，所有 VRM 通用
  'Angry', 'Blush', 'Jump', 'Relax', 'Sad', 'Sleepy'];
S.clipPool = CLIPS.join(','); // 断言用：大动作池内容上报（十二轮 5→11）
const vrmaCache = Object.create(null);   // name -> VRMAnimation
let mixer = null;                        // 随模型重建
let clipState = 'off';                   // off | play | return
let clipName = '', clipDur = 0, clipTime = 0, lastClipIdx = -1;
let restPose = null;                     // Map 骨名 -> {q,p}（applyRestPose 之后的静止姿，含播放时补拍的手指骨）
let activeClip = null;                   // 当前在造 clip（收拍时 uncacheClip 防 mixer 缓存只增不减，评审 Minor-2）
let procFade = 1;                        // 片段结束后程序化幅度的恢复系数 0..1

const REST_BONES = ['hips', 'spine', 'chest', 'upperChest', 'neck', 'head',
  'leftShoulder', 'rightShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'leftToes',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot', 'rightToes'];

/** 拍静止姿快照（mount 里 applyRestPose 之后调）：缺失骨自动跳 */
function captureRest(model) {
  const map = new Map();
  try {
    const h = model.humanoid;
    if (!h || !h.getNormalizedBoneNode) return map;
    for (const n of REST_BONES) {
      const b = h.getNormalizedBoneNode(n);
      if (b) map.set(n, { q: b.quaternion.clone(), p: b.position.clone() });
    }
  } catch (e) {}
  return map;
}

/** 拉 .vrma（GLB 容器）→ VRMAnimation，全局缓存；promise 去重（评审建议）：
    preloadClips 与登场挥手同帧发起时不再双下载双解析 */
const vrmaPending = Object.create(null);
async function loadVRMA(name) {
  if (vrmaCache[name]) return vrmaCache[name];
  if (vrmaPending[name]) return vrmaPending[name];
  vrmaPending[name] = (async () => {
    const resp = await fetch('pet://local/pet_assets/vrma/' + name + '.vrma');
    if (!resp.ok) throw new Error('fetch ' + resp.status);
    const buf = await resp.arrayBuffer();
    const loader = new GLTFLoader();
    loader.register((parser) => new VRMAnimationLoaderPlugin(parser));
    const gltf = await loader.parseAsync(buf, '');
    const anims = gltf.userData && gltf.userData.vrmAnimations;
    if (!anims || !anims.length) throw new Error('not a VRMA');
    vrmaCache[name] = anims[0];
    delete vrmaPending[name];
    return anims[0];
  })();
  vrmaPending[name].catch(() => { delete vrmaPending[name]; }); // 失败不永久占位，下次可重试
  return vrmaPending[name];
}

function preloadClips() {
  for (const n of CLIPS) loadVRMA(n).catch((e) => { S.clipErr = n + ':' + String(e && e.message || e).slice(0, 60); });
}

/** 播一段 VRMA（只造 humanoid 轨道；表情/lookAt 轨道故意不取，脸部归课堂管线） */
async function playClip(name) {
  if (!vrm) return false;
  if (clipState !== 'off') return 'busy';
  try {
    const anim = await loadVRMA(name);
    // 异步窗口内可能切了形象/已在播：重新检查再落拍
    if (!vrm) return false;
    if (clipState !== 'off') return 'busy';
    if (!mixer) mixer = new THREE.AnimationMixer(vrm.scene);
    const meta = (vrm.meta && vrm.meta.metaVersion === '0') ? '0' : '1';
    const tracks = createVRMAnimationHumanoidTracks(anim, vrm.humanoid, meta);
    const list = [...tracks.rotation.values(), ...tracks.translation.values()];
    if (!list.length) { S.clipErr = 'no humanoid tracks'; return false; }
    // 补拍被驱动却不在快照里的骨（评审 Major-1）：素材实驱动 51 骨含 30 手指骨，
    // REST_BONES 未覆手指——不现拍当前姿（手指从不被程序化层写，当前=静止），
    // 播完归位循环扫不到它们，手指会永久定格末帧姿态
    if (restPose) {
      for (const n of tracks.rotation.keys()) {
        if (!restPose.has(n)) {
          const b = vrm.humanoid.getNormalizedBoneNode(n);
          if (b) restPose.set(n, { q: b.quaternion.clone(), p: b.position.clone() });
        }
      }
      for (const n of tracks.translation.keys()) {
        if (!restPose.has(n)) {
          const b = vrm.humanoid.getNormalizedBoneNode(n);
          if (b) restPose.set(n, { q: b.quaternion.clone(), p: b.position.clone() });
        }
      }
    }
    const clip = new THREE.AnimationClip(name, anim.duration, list);
    const action = mixer.clipAction(clip);
    action.setLoop(THREE.LoopOnce, 1);
    action.clampWhenFinished = false;
    action.reset().play();
    clipName = name; clipDur = anim.duration || 3; clipTime = 0;
    clipState = 'play';
    activeClip = clip;
    S.clip = name; S.clipW = 1; S.clipDur = Math.round(clipDur * 10) / 10;
    return true;
  } catch (e) {
    S.clipErr = String(e && e.message || e).slice(0, 80);
    return false;
  }
}

/** 收拍：进归位阶段（定格末帧姿态是大忌，必须回到 restPose 再交还程序化层） */
function endClip() {
  if (mixer) {
    try { mixer.stopAllAction(); } catch (e) {}
    // 同形象反复炫耀时 mixer 按 uuid 缓存 action 只增不减（评审 Minor-2），显式弃用
    if (activeClip) { try { mixer.uncacheClip(activeClip); } catch (e) {} activeClip = null; }
  }
  clipName = ''; clipTime = 0;
  clipState = 'return';
  S.clip = ''; S.clipW = 0;
}

/** 归位：全部被拍骨骼 slerp/lerp 回静止姿，收敛或 0.8s 封顶后交还程序化层 */
function returnToRest(dt) {
  clipTime += dt;
  const k = 1 - Math.exp(-dt / 0.18);
  let done = true;
  try {
    const h = vrm.humanoid;
    if (restPose && h && h.getNormalizedBoneNode) {
      for (const [n, r] of restPose) {
        const b = h.getNormalizedBoneNode(n);
        if (!b) continue;
        b.quaternion.slerp(r.q, k);
        b.position.lerp(r.p, k);
        if (b.quaternion.angleTo(r.q) > 0.02 || b.position.distanceToSquared(r.p) > 1e-6) done = false;
      }
    }
  } catch (e) { done = true; }
  if (done || clipTime > 0.8) {
    clipState = 'off'; procFade = 0;
    // 十二轮用户裁定「不要总 reset 回立正」：归位完成即打标记，下帧待机链路顺势
    // 接一个小动作（做完大事后的余韵），不再回到木桩站姿干等下一次排期
    afterClip = true;
  }
}

/* ==================================================== 主循环 */
let last = performance.now();
function tick(now) {
  requestAnimationFrame(tick);
  let dt = (now - last) / 1000; last = now;
  if (!(dt > 0)) return;
  if (dt > 0.1) dt = 0.1; // 后台/掉帧钳制，避免大跳

  // 情绪到期回落
  if (emotionExpireAt && now > emotionExpireAt) { setMainEmotion('neutral', 0); emotionExpireAt = 0; }

  // Live2D 腿：pixi 自带 ticker 渲染，本循环只喂参数叠加与气泡跟随
  if (l2d && l2d.ready) {
    l2d.tick(dt, now);
    positionBubble();
    return;
  }

  if (vrm) {
    applyExpressions(dt);
    applyBlink(dt, now);
    applyJaw(dt);
    applyBody(dt, now);
    // VRMA 层：片段在播时 mixer 必须赶在 vrm.update 前写归一化骨骼（官方时序）；
    // 时长判定双保险：mixer 'finished' 事件依赖 update 刚好越界，自行累加 clipTime 封顶
    if (clipState === 'play') {
      mixer.update(dt);
      clipTime += dt;
      if (clipTime >= clipDur + 0.05) endClip();
    } else if (clipState === 'return') {
      returnToRest(dt);
    }
    S.cs = clipState; // 十二轮：归位阶段对 e2e 可观测（off/play/return）
    try { vrm.update(dt); } catch (e) {}
  }
  // 说话推近脸部 / 说完拉回全身：两机位指数平滑（时间常数 0.22s）。
  // 判定与 applyBody 同口径（评审 Minor-1）：长句气泡 6s 兜底消失但音量还在时仍算说话
  // 十一轮用户裁定（盯上课镜头晕）：上课期间（课堂连接）恒保持脸部近镜头，
  // 句间停顿/静默思考都不再拉回全身；下课（断开）才恢复「说话推近、说完拉回」
  const zk = 1 - Math.exp(-dt / 0.22);
  const tgt = (S.lesson || S.speaking || jawLevel > 0.02) ? camFace : camHome;
  camera.position.lerp(tgt.pos, zk);
  _camLook.lerp(tgt.look, zk);
  camera.lookAt(_camLook);
  S.camDist = Math.round(camera.position.distanceTo(_camLook) * 100) / 100;
  positionBubble(); // 气泡跟随头顶（隐藏时内部早退，零开销）
  renderer.render(scene, camera);
}

/** 各表情 current 向 targets 以时间常数逼近，写回 expressionManager（缺失自动跳） */
function applyExpressions(dt) {
  const k = 1 - Math.exp(-dt / 0.12); // ≈0.3s 到位
  for (const name of EMOTION_KEYS) {
    const t = targets[name] || 0;
    current[name] = (current[name] || 0) + (t - (current[name] || 0)) * k;
    if (current[name] < 0.001) { current[name] = 0; }
    if (hasExpr(name)) { try { vrm.expressionManager.setValue(name, current[name]); } catch (e) {} }
  }
}

/* 眨眼：主表情权重高时略微抑制，避免笑眼打架；blink 缺失则整体跳过 */
function applyBlink(dt, now) {
  if (blinkPhase < 0 && now >= nextBlinkAt) { blinkPhase = 0; }
  if (blinkPhase >= 0) {
    const dur = BLINK_MS / 1000;
    blinkPhase += dt / dur;
    const closed = blinkPhase < 0.5 ? blinkPhase * 2 : (1 - blinkPhase) * 2;
    const damp = 1 - 0.5 * (current.happy || 0); // 笑时半闭眼
    const v = Math.max(0, Math.min(1, closed)) * damp;
    if (hasExpr('blink')) { try { vrm.expressionManager.setValue('blink', v); } catch (e) {} }
    if (blinkPhase >= 1) { blinkPhase = -1; nextBlinkAt = now + rand(2500, 6000); }
  }
}

/* 口型：jawLevel 目标，按时间 attack/release 平滑；jawOpen 优先，回落 aa */
function applyJaw(dt) {
  const tau = jawLevel > jawCur ? JAW_ATTACK : JAW_RELEASE;
  const k = 1 - Math.exp(-dt / tau);
  jawCur += (jawLevel - jawCur) * k;
  if (jawCur < 0.001) jawCur = 0;
  S.jaw = jawCur;
  // 说话时音量也顺带轻微回落情绪强度，避免表情+口型叠加过冲（观感自然）
  const open = Math.min(1, jawCur);
  if (hasExpr('jawOpen')) { try { vrm.expressionManager.setValue('jawOpen', open); } catch (e) {} }
  else if (hasExpr('aa')) { try { vrm.expressionManager.setValue('aa', open); } catch (e) {} }
}

/* 身体驱动：待机微动（呼吸+头轻摆）+ 说话动作（点头/摆手/身摆）。
   2026-11-28 重写：骨骼一律改 normalized 节点并全部「赋值式」写入——
   vrm.update() 每帧会把 normalized 姿态拷到 raw 骨架，改 raw 会被覆盖（旧 idle 头摆
   因此从未生效）；归一化节点自身不会自动复位，+= 会无限累积，必须 = 写绝对值。 */
let speakK = 0; // 说话动作权重（0→1 快起 0.15s，说完慢收 0.35s）

/* 情绪动作库（2026-11-28 用户裁定：不同情绪配不同说话动作）：
   nodF/nodAmp 点头频率幅度；swayF/swayAmp 躯干摆动；armF/armAmp 前臂摆；
   lean 身体前倾(负)/后仰(正)；headTilt 歪头；headDown 低头(正)/抬头(负)。
   happy 活泼快弹、sad 低落慢垂、angry 用力前倾、surprised 夸张后仰、relaxed 慵懒歪头。 */
const MOODS = {
  neutral:   { nodF: 7.3,  nodAmp: 0.055, swayF: 1.7, swayAmp: 0.045, armF: 3.4, armAmp: 0.30, lean: 0,     headTilt: 0,    headDown: 0 },
  happy:     { nodF: 9.5,  nodAmp: 0.075, swayF: 2.6, swayAmp: 0.070, armF: 5.0, armAmp: 0.55, lean: -0.03, headTilt: 0.06, headDown: -0.02 },
  sad:       { nodF: 3.2,  nodAmp: 0.035, swayF: 0.9, swayAmp: 0.025, armF: 1.8, armAmp: 0.10, lean: 0.06,  headTilt: 0,    headDown: 0.09 },
  angry:     { nodF: 11.0, nodAmp: 0.090, swayF: 3.2, swayAmp: 0.060, armF: 6.2, armAmp: 0.65, lean: -0.06, headTilt: 0,    headDown: 0.03 },
  relaxed:   { nodF: 5.0,  nodAmp: 0.045, swayF: 1.2, swayAmp: 0.050, armF: 2.6, armAmp: 0.22, lean: 0.02,  headTilt: 0.10, headDown: 0 },
  surprised: { nodF: 8.2,  nodAmp: 0.060, swayF: 2.2, swayAmp: 0.050, armF: 4.2, armAmp: 0.50, lean: 0.05,  headTilt: -0.05, headDown: -0.05 },
};
/* 随机微调（同情绪内防机械循环）：每 2.5~4s 重摇一次目标参数（基础值×0.8~1.25），
   moodCur 以 0.3s 时间常数向目标平滑逼近，参数切换无突变。 */
const moodTarget = Object.assign({}, MOODS.neutral);
const moodCur = Object.assign({}, MOODS.neutral);
let moodReseedAt = 0;
/* 左右顾盼：说话时每 2~3.5s 大幅换向；待机时每 4~7s 小幅东张西望（五轮裁定：待机也要动） */
let headYaw = 0, headYawT = 0, headYawAt = 0;
/* 振荡器相位（评审 M1：相位累加式，禁 sin(t*f)） */
let nodPh = 0, swayPh = 0, armPh = 0;
/* 待机肢体动作（2026-11-28 五轮用户裁定：不说话也要有肢体动作）：
   idleK 与 speakK 互补平滑；待机=慢幅摆臂+重心慢晃+低频东张西望；
   另每 8~15s 随机来一个小动作（进入待机 3~6s 首次，防久等；说话立即打断）。 */
let idleK = 0;
let idleArmPh = 0, idleSwayPh = 0;
let gesture = '', gestureT = 0, gestureAt = 0;
let afterClip = false; // 大动作归位刚完成→顺势接余韵（十二轮，returnToRest 置位）
let lastGesture = -1;  // 小动作不重复上一个（十二轮；评审 T2：初值用 -1 对齐索引型）
let autoClipAt = 0; // 待机自动表演排期（2026-11-29 用户实报「一个姿势」：程序化微动作幅度太小，需周期性全身大动作）
/* 小动作池（十二轮扩容 4→10，用户裁定「待机动作要丰富、别总循环那几个」）：
   新增摊手/叹气/探头/抬头低头/招手/小晃（均经截图识图定稿），全部只用 VRM 标准骨，
   任意 VRM 模型通用；GDUR 是各自时长（sigh 慢、waveHi 紧凑）。 */
const GESTURES = ['tilt', 'nod', 'stretch', 'lookAround', 'doh', 'sigh', 'peek', 'lookUp', 'waveHi', 'sway'];
const GDUR = { tilt: 2.2, nod: 2.2, stretch: 2.2, lookAround: 2.2, doh: 1.7, sigh: 2.9, peek: 2.5, lookUp: 2.7, waveHi: 2.2, sway: 2.0 };
S.gPool = GESTURES.join(','); // 断言用：池内容上报
function pickGesture() {
  let gi;
  do { gi = (Math.random() * GESTURES.length) | 0; } while (GESTURES.length > 1 && gi === lastGesture);
  lastGesture = gi;
  return GESTURES[gi];
}
/* 上臂/肩的静止基准（垂臂不是 0°，绝对值写会钉臂）：mount 后拍快照，偏移量另加。
   十二轮评审 T1：必须在 applyRestPose 之后调用，拍到的才是「自然垂臂」终态 */
let limbBase = null;
function snapLimbBase() {
  try {
    const h = vrm.humanoid;
    const bz = (n) => { const b = h.getNormalizedBoneNode(n); return b ? b.rotation.z : 0; };
    const by = (n) => { const b = h.getNormalizedBoneNode(n); return b ? b.rotation.y : 0; };
    limbBase = { lu: bz('leftUpperArm'), ru: bz('rightUpperArm'), ls: by('leftShoulder'), rs: by('rightShoulder') };
  } catch (e) { limbBase = null; }
}
let prevTalking = false; // talking 切换沿检测（评审 Minor-2）
/* 小动作分量的平滑当前值（评审 Minor-1）：打断时目标归零但当前值按 0.12s 常数回落，无瞬跳 */
let gTiltC = 0, gNodC = 0, gArmC = 0, gLeanC = 0, gYawC = 0;
let gShlC = 0, gShrC = 0, gUaLC = 0, gUaRC = 0, gSwayC = 0, gNod2C = 0; // 十二轮新分量：双肩/双上臂/双腿晃/慢俯仰

function applyBody(dt, now) {
  // 待机动作常活（2026-11-28 用户裁定：人物一出来就要随机有动作）：
  // 原「>30s 无事件早退」省电闸已删——宠物是陪学伙伴，静止装死比多几帧渲染更糟
  idleHead += dt;
  const h = vrm.humanoid;
  if (!h || !h.getNormalizedBoneNode) return;
  // 说话权重平滑：气泡在屏或音量非零都算说话
  const talking = S.speaking || jawLevel > 0.02;
  speakK += ((talking ? 1 : 0) - speakK) * (1 - Math.exp(-dt / (talking ? 0.15 : 0.35)));
  if (speakK < 0.005) speakK = 0;
  S.speakK = Math.round(speakK * 100) / 100;
  // 情绪风格：基础参数取当前主情绪，定期随机微调。
  // 乘性缩放对 0 值参数恒得 0（评审 m2，有意为之：neutral 的端正维度不抖）。
  if (now >= moodReseedAt) {
    moodReseedAt = now + rand(2500, 4000);
    const base = MOODS[S.expr] || MOODS.neutral;
    for (const k in base) moodTarget[k] = base[k] * rand(0.8, 1.25);
    S.moodSeed++;
  }
  const mk = 1 - Math.exp(-dt / 0.3);
  for (const k in moodTarget) moodCur[k] += (moodTarget[k] - moodCur[k]) * mk;
  S.mood = MOODS[S.expr] ? S.expr : 'neutral';
  S.moodF = Math.round(moodCur.nodF * 10) / 10;
  // 待机权重：与说话互补（0.6s 常数，比 speakK 慢，避免句间停顿动作跳变）
  idleK += ((talking ? 0 : 1) - idleK) * (1 - Math.exp(-dt / 0.6));
  if (idleK < 0.005) idleK = 0;
  S.idleK = Math.round(idleK * 100) / 100;
  // talking 切换沿立即按新档位重摇顾盼（评审 Minor-2：防沿用旧档位最长 7s）
  if (talking !== prevTalking) { headYawAt = 0; prevTalking = talking; }
  // 左右顾盼：说话大幅高频，待机小幅低频（十二轮待机档提密：4~7s→2.5~5s，±0.12→±0.2）
  if (now >= headYawAt) {
    if (talking) { headYawAt = now + rand(2000, 3500); headYawT = rand(-0.22, 0.22); }
    else { headYawAt = now + rand(2500, 5000); headYawT = rand(-0.2, 0.2); }
  }
  headYaw += (headYawT - headYaw) * (1 - Math.exp(-dt / 0.4));
  S.headYaw = Math.round(headYaw * 100) / 100;
  // 待机随机小动作：说话立即打断并清排期；进入待机先排 3~6s 首次
  if (talking) { gesture = ''; gestureT = 0; gestureAt = 0; autoClipAt = 0; afterClip = false; } // 说话结束不秒接大动作（评审 Minor-3）
  // 十一轮评审 M1：上课近镜头常驻时不加课——全身 VRMA 大动作/伸懒腰/大幅东张西望
  // 会把头甩出特写框；课堂静默期只留呼吸/眨眼/顾盼微动作（老师倾听态）
  else if (idleK > 0.5 && !S.lesson) {
    // 十二轮「不立正」：大动作刚归位→不等排期，立刻接一个小动作做余韵过渡
    if (afterClip) {
      afterClip = false;
      if (!gesture) { gesture = pickGesture(); gestureT = 0; gestureAt = now + rand(6000, 11000); }
    }
    if (gestureAt === 0) gestureAt = now + rand(3000, 6000);
    if (!gesture && now >= gestureAt) {
      gesture = pickGesture();
      gestureT = 0;
      gestureAt = now + rand(6000, 11000); // 十二轮：池子变大后节奏略加密 8~15→6~11s
    }
    // 待机自动表演（用户裁定：人物要一直有看得见的生命感）：首次 8~14s，之后每 8~16s
    // （十二轮再加密：木桩空窗期减半）；随机播一段全身 VRMA 大动作（与炫耀同一素材池、
    // 不重复上一次）；正在播时不抢拍
    if (autoClipAt === 0) autoClipAt = now + rand(8000, 14000);
    if (now >= autoClipAt && clipState === 'off') {
      autoClipAt = now + rand(8000, 16000);
      let ai;
      do { ai = (Math.random() * CLIPS.length) | 0; } while (CLIPS.length > 1 && ai === lastClipIdx);
      lastClipIdx = ai;
      playClip(CLIPS[ai]);
    }
  }
  // 小动作包络（各自时长单峰）：原 4 种 + 十二轮新增 6 种（摊手/叹气/探头/抬头/招手/小晃）
  let gTilt = 0, gNod = 0, gArm = 0, gLean = 0, gYaw = 0;
  let gShl = 0, gShr = 0, gUaL = 0, gUaR = 0, gSway = 0, gNod2 = 0;
  if (gesture) {
    gestureT += dt;
    const D = GDUR[gesture] || 2.2;
    if (gestureT >= D) { gesture = ''; }
    else {
      const env = Math.sin(Math.PI * gestureT / D);
      if (gesture === 'tilt') gTilt = env * 0.12;
      else if (gesture === 'nod') gNod = Math.sin(gestureT * 9) * 0.05 * env;
      else if (gesture === 'stretch') { gArm = env * 0.7; gLean = env * 0.04; }
      else if (gesture === 'lookAround') gYaw = Math.sin(gestureT * 2.6) * 0.22 * env;
      else if (gesture === 'doh') { gShl = env * 0.45; gShr = env * 0.45; gUaL = env * 0.12; gUaR = env * 0.12; gNod2 = -env * 0.05; } // 摊手耸肩「谁知道呢」（识图定名：肩 y 旋转真实效果就是摊手）
      else if (gesture === 'sigh') { gLean = env * 0.09; gNod2 = env * 0.09; } // 叹气前倾低头（去塌肩分量：识图显示肩旋转会把手臂带飘）
      else if (gesture === 'peek') { gTilt = env * 0.2; gYaw = env * 0.14; gLean = env * 0.045; }
      else if (gesture === 'lookUp') gNod2 = Math.sin(gestureT * 2.3 - 1.1) * 0.16 * env; // 先抬眼后低头
      else if (gesture === 'waveHi') gUaR = env * (0.8 + Math.sin(gestureT * 8) * 0.35); // 整臂侧举摆动打招呼（肘弯轴逐模型异，程序化不可靠；精细挥手交给 VRMA Goodbye）
      else if (gesture === 'sway') { gSway = Math.sin(gestureT * 5) * 0.06 * env; gTilt = env * 0.05; } // 站姿左右小晃（小孩式，可爱调性）
    }
  }
  S.gesture = gesture;
  // 分量平滑（评审 Minor-1）：打断时目标归零，当前值 0.12s 回落，不一帧跳变
  const gk = 1 - Math.exp(-dt / 0.12);
  gTiltC += (gTilt - gTiltC) * gk; gNodC += (gNod - gNodC) * gk;
  gArmC += (gArm - gArmC) * gk; gLeanC += (gLean - gLeanC) * gk; gYawC += (gYaw - gYawC) * gk;
  gShlC += (gShl - gShlC) * gk; gShrC += (gShr - gShrC) * gk;
  gUaLC += (gUaL - gUaLC) * gk; gUaRC += (gUaR - gUaRC) * gk;
  gSwayC += (gSway - gSwayC) * gk; gNod2C += (gNod2 - gNod2C) * gk;

  // 振荡器一律相位累加（评审 M1）：sin(t*f) 在频率渐变时会产生 t*Δf 的附加相位速度，
  // 随 uptime 线性放大成逐帧乱抖；相位累加与运行时长无关，过渡天然连续。
  nodPh += moodCur.nodF * dt; swayPh += moodCur.swayF * dt; armPh += moodCur.armF * dt;
  idleArmPh += 1.9 * dt; idleSwayPh += 1.1 * dt; // 十二轮：频率微提（原 1.6/0.9）
  const t = now / 1000;
  const nod = (Math.sin(nodPh) * moodCur.nodAmp + Math.sin(t * 2.1) * 0.02) * speakK;
  const sway = Math.sin(swayPh) * moodCur.swayAmp * speakK;
  const idleArm = Math.sin(idleArmPh) * 0.12 * idleK;   // 待机摆臂（十二轮 0.08→0.12，不再是几乎看不出）
  const idleSway = Math.sin(idleSwayPh) * 0.035 * idleK; // 待机重心慢晃（0.02→0.035）
  // 呼吸（scale 不被 humanoid.update 拷贝，写 raw chest 即可）——片段层不碰 scale，播中也保持
  let chest = null;
  try { chest = h.getRawBoneNode('chest'); } catch (e) {}
  if (chest) {
    const br = 1 + Math.sin(idleHead * breath.rate) * breath.amp;
    chest.scale.set(br, br, br);
  }
  // 融合协议门控（融合协议见 VRMA 片段层头注）：play/return 期间归一化骨骼属于
  // 片段/restPose 所有，程序化层不写；交还后幅度乘 procFade 从 0 爬回 1（0.25s）无跳变
  if (clipState !== 'off') { S.gUaR = 0; return; } // 评审 N5：clip 期观测位同步归零，不留陈旧值
  procFade += (1 - procFade) * (1 - Math.exp(-dt / 0.25));
  if (procFade > 0.995) procFade = 1;
  const pf = procFade;
  // 头部：待机轻摆 + 说话点头/低头/歪头/顾盼（赋值式，基准即待机值）
  let head = null;
  try { head = h.getNormalizedBoneNode('head'); } catch (e) {}
  if (head) {
    head.rotation.z = (Math.sin(idleHead * 0.55) * 0.05 + moodCur.headTilt * speakK + gTiltC) * pf;
    head.rotation.x = (Math.sin(idleHead * 0.38) * 0.035 + nod + moodCur.headDown * speakK + gNodC + gNod2C) * pf;
    head.rotation.y = (headYaw * Math.max(speakK, idleK * 0.7) + gYawC) * pf;
  }
  // 双肩（十二轮新增写骨）：基准不受 pf 影响（归位爬升期不把肩抬进画面），只淡入偏移
  let lsh = null, rsh = null;
  try { lsh = h.getNormalizedBoneNode('leftShoulder'); rsh = h.getNormalizedBoneNode('rightShoulder'); } catch (e) {}
  if (limbBase) {
    if (lsh) lsh.rotation.y = limbBase.ls + gShlC * pf;
    if (rsh) rsh.rotation.y = limbBase.rs - gShrC * pf; // 镜像：同正值得对称耸肩
  }
  // 躯干：说话摆+前倾后仰 / 待机重心慢晃+小动作后仰
  let spine = null;
  try { spine = h.getNormalizedBoneNode('spine'); } catch (e) {}
  if (spine) { spine.rotation.z = (sway + idleSway + gSwayC) * pf; spine.rotation.x = (moodCur.lean * speakK + gLeanC) * pf; }
  // 上臂（十二轮）：摊手外撑/招手侧举，同样基准另加偏移
  let lua = null, rua = null;
  try { lua = h.getNormalizedBoneNode('leftUpperArm'); rua = h.getNormalizedBoneNode('rightUpperArm'); } catch (e) {}
  if (limbBase) {
    if (lua) lua.rotation.z = limbBase.lu + gUaLC * pf;
    if (rua) {
      rua.rotation.z = limbBase.ru - gUaRC * pf; // 镜像对称
      S.gUaR = Math.round(-gUaRC * pf * 100) / 100; // 断言用：右上臂实际偏移量（waveHi 抬手证据）
    }
  }
  // 前臂：说话交替摆 / 待机慢幅摆 / 小动作双臂上伸（基准 z=0，rest pose 的 x 微屈不动）
  const swing = Math.sin(armPh) * moodCur.armAmp * speakK;
  let la = null, ra = null;
  try { la = h.getNormalizedBoneNode('leftLowerArm'); ra = h.getNormalizedBoneNode('rightLowerArm'); } catch (e) {}
  if (la) la.rotation.z = (swing + idleArm + gArmC) * pf;
  if (ra) ra.rotation.z = (-swing - idleArm - gArmC) * pf;
}

/* 尺寸自适应（窗被主进程改变时） */
window.addEventListener('resize', () => {
  const w = canvas.clientWidth || PETW(), h = canvas.clientHeight || PETH();
  renderer.setSize(w, h, false);
  camera.aspect = w / h; camera.updateProjectionMatrix();
  if (l2d && l2d.ready && l2dMount) l2d.resize(l2dMount.clientWidth || w, l2dMount.clientHeight || h);
});
function PETW() { return 260; } function PETH() { return 300; }

requestAnimationFrame(tick);
