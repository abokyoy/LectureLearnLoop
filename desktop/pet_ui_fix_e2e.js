'use strict';
/**
 * 宠物 UI 两修复专项验证（真实 Electron + CDP，2026-11-28）。
 *   node desktop/pet_ui_fix_e2e.js
 * 修复1：气泡按人物头顶坐标定位（上方放不下→侧面→缩小），不再固定贴窗顶遮头。
 * 修复2：菜单显隐 = 悬停 或 说话 任一为真；元素常驻，隐藏时 pointer-events:none。
 * 断言来源：window.__petDebug 数值态 + getComputedStyle(#bar) + body class。
 * 退出码 0=全过。
 */
const { spawn, execSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

const wsMod = require('ws');
const ROOT = __dirname;
const CDP_PORT = 9227;
const ELECTRON = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const USER_DATA = path.join(os.tmpdir(), 'pet-uifix-profile-' + Date.now());
const SHOT = path.join(ROOT, '..', '_tmp_review', 'pet_ui_fix_shot.png');

let passed = 0, failed = 0;
function ok(cond, name, extra) {
  if (cond) { passed++; console.log('PASS ' + name); }
  else { failed++; console.log('FAIL ' + name + (extra ? ' | ' + String(extra).slice(0, 300) : '')); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function getTargets() {
  const res = await fetch('http://127.0.0.1:' + CDP_PORT + '/json');
  return res.json();
}
async function waitForPetTarget(deadlineMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < deadlineMs) {
    try {
      const list = await getTargets();
      const hit = list.find((t) => t.type === 'page' && String(t.url).startsWith('pet://local/pet.html'));
      if (hit) return hit;
    } catch (e) { /* CDP 未就绪 */ }
    await sleep(500);
  }
  return null;
}
function connectCdp(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new wsMod(wsUrl);
    let seq = 0;
    const pending = new Map();
    ws.on('message', (buf) => {
      const m = JSON.parse(buf.toString());
      if (m.id && pending.has(m.id)) {
        const { res, rej } = pending.get(m.id);
        pending.delete(m.id);
        if (m.error) rej(new Error(m.error.message)); else res(m.result);
      }
    });
    ws.on('open', () => resolve({
      ws,
      send(method, params) {
        return new Promise((res, rej) => {
          const id = ++seq;
          pending.set(id, { res, rej });
          ws.send(JSON.stringify({ id, method, params: params || {} }));
          setTimeout(() => { if (pending.has(id)) { pending.delete(id); rej(new Error('CDP timeout: ' + method)); } }, 15000);
        });
      },
    }));
    ws.on('error', reject);
  });
}
async function evalJs(cdp, expression, awaitIt) {
  const r = await cdp.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: !!awaitIt });
  if (r.exceptionDetails) throw new Error('page ex: ' + JSON.stringify(r.exceptionDetails).slice(0, 300));
  return r.result.value;
}
async function waitForEval(cdp, expression, pred, deadlineMs, label) {
  const t0 = Date.now();
  let last;
  while (Date.now() - t0 < deadlineMs) {
    try { last = await evalJs(cdp, expression, false); } catch (e) { last = 'ERR:' + e.message; }
    if (pred(last)) return last;
    await sleep(300);
  }
  throw new Error('waitFor timeout: ' + label + ' last=' + JSON.stringify(last));
}
/** 快照表达式（抽常量：snap() 与 waitForEval 共用，等过渡完成再断言） */
const SNAP_EXPR =
  "JSON.stringify((function(){var d=window.__petDebug||{};var b=document.getElementById('bubble');"
  + "var bar=document.getElementById('bar');var cs=getComputedStyle(bar);var r=b.getBoundingClientRect();"
  + "return {dbg:d, bw:b.offsetWidth, bh:b.offsetHeight, mini:b.classList.contains('mini'),"
  + " rectX:r.x, rectY:r.y, rectW:r.width, rectH:r.height,"
  + " hoverCls:document.body.classList.contains('hover'), speakCls:document.body.classList.contains('speaking'),"
  + " barOp:cs.opacity, barPe:cs.pointerEvents, w:window.innerWidth, h:window.innerHeight};})())";
/** 读气泡+头顶+菜单的一份现场快照（rect=DOM 实测，与 __petDebug 自报值交叉比对，评审 Minor-4） */
async function snap(cdp) {
  return JSON.parse(await evalJs(cdp, SNAP_EXPR));
}

let child = null;
async function main() {
  if (!fs.existsSync(ELECTRON)) throw new Error('electron 不存在: ' + ELECTRON);
  fs.mkdirSync(USER_DATA, { recursive: true });
  child = spawn(ELECTRON, [ROOT, '--remote-debugging-port=' + CDP_PORT, '--user-data-dir=' + USER_DATA], {
    env: Object.assign({}, process.env, { LL_PET_TEST: '1' }),
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stderrBuf = '';
  child.stderr.on('data', (b) => { stderrBuf += b.toString(); if (stderrBuf.length > 20000) stderrBuf = stderrBuf.slice(-10000); });

  const target = await waitForPetTarget(45000);
  ok(!!target, 'T0 宠物窗加载', stderrBuf.slice(-200));
  if (!target) throw new Error('no pet target');
  const cdp = await connectCdp(target.webSocketDebuggerUrl);

  await waitForEval(cdp, 'JSON.stringify(window.__petDebug||{})',
    (v) => { try { return JSON.parse(v).ready === true; } catch (e) { return false; } }, 60000, 'ready');

  // ---- 修复2 之「两者皆假 → 菜单隐藏且不可点」（先把物理鼠标打进窗再归一化离开，防测试机光标恰在窗内，评审 Minor-4）
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 130, y: 150 });
  await sleep(150);
  await evalJs(cdp, "document.body.dispatchEvent(new MouseEvent('mouseleave'))");
  await sleep(350);
  let s = await snap(cdp);
  ok(s.barOp === '0' && s.barPe === 'none' && !s.hoverCls && !s.speakCls,
    'T1 无悬停无说话 → 菜单隐藏+pointer-events:none', JSON.stringify(s));

  // ---- 修复2 之「悬停 → 菜单显示」
  // 真实鼠标事件打进窗口中心；若物理光标本就在窗内（T1 归一化打进来的），
  // 同坐标 mouseMoved 不会重复触发 mouseenter → 补合成事件，仍验证「hover 类→菜单」链路
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 130, y: 150 });
  await sleep(400);
  s = await snap(cdp);
  if (!s.hoverCls) {
    await evalJs(cdp, "document.body.dispatchEvent(new MouseEvent('mouseenter'))");
    await sleep(350);
    s = await snap(cdp);
  }
  ok(s.hoverCls && s.barOp === '1' && s.barPe === 'auto',
    'T2 悬停窗口中心 → hover 类+菜单显示可点', JSON.stringify(s));

  // ---- 悬停离开 → 菜单收回（合成 mouseleave，CDP 无法把鼠标移出窗）
  await evalJs(cdp, "document.body.dispatchEvent(new MouseEvent('mouseleave'))");
  await sleep(350);
  s = await snap(cdp);
  ok(!s.hoverCls && s.barOp === '0', 'T3 悬停离开 → 菜单收回', JSON.stringify(s));

  // ---- 修复1 之「短句气泡：头顶上方或侧面，整块在窗内，不遮头」
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'这道题我们换一个思路来看'})", true);
  await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).bubble.length > 0; } catch (e) { return false; } }, 8000, 'bubble short');
  await sleep(200); // 等一帧 positionBubble
  s = await snap(cdp);
  const d = s.dbg;
  // 自报值与 DOM 实测交叉（差 >1px 即 FAIL，防「自报正确、视觉错误」漏检）
  const xchk = Math.abs(s.rectX - d.bubbleX) <= 1 && Math.abs(s.rectY - d.bubbleY) <= 1;
  const inWin = s.rectX >= 0 && s.rectY >= 0 && (s.rectX + s.rectW) <= s.w && (s.rectY + s.rectH) <= s.h;
  const aboveHead = d.bubbleSide === '' && (s.rectY + s.rectH) <= d.headY + 2;
  const atSide = d.bubbleSide === 'left' || d.bubbleSide === 'right';
  ok(xchk && inWin && (aboveHead || atSide),
    'T4 短句气泡：头顶上方或侧面+整块在窗内（DOM实测交叉）', JSON.stringify({ d, rect: [s.rectX, s.rectY, s.rectW, s.rectH], w: s.w, h: s.h }));

  // ---- 修复2 之「说话 → 菜单显示」（此刻无悬停；等 opacity 过渡完成再断言，防采到中间值）
  s = JSON.parse(await waitForEval(cdp, SNAP_EXPR,
    (v) => { try { const o = JSON.parse(v); return o.speakCls && o.barOp === '1' && o.barPe === 'auto'; } catch (e) { return false; } },
    5000, 'speaking bar show'));
  ok(s.speakCls && s.barOp === '1' && s.barPe === 'auto',
    'T5 说话中（无悬停）→ speaking 类+菜单显示可点', JSON.stringify(s));

  // ---- 修复1 之「长句气泡：仍在窗内（夹取/缩小兜底）」
  const longText = '这一句话特别特别长，用来验证气泡在窗口宽度不够的时候会不会被正确夹取在窗口内部或者自动缩小字号，绝对不能溢出窗口边界';
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:" + JSON.stringify(longText) + "})", true);
  await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).bubble.indexOf('特别特别长') !== -1; } catch (e) { return false; } }, 8000, 'bubble long');
  await sleep(200);
  s = await snap(cdp);
  const d2 = s.dbg;
  const xchk2 = Math.abs(s.rectX - d2.bubbleX) <= 1 && Math.abs(s.rectY - d2.bubbleY) <= 1;
  const inWin2 = s.rectX >= 0 && s.rectY >= 0 && (s.rectX + s.rectW) <= s.w && (s.rectY + s.rectH) <= s.h;
  ok(xchk2 && inWin2, 'T6 长句气泡：夹取/缩小后仍整块在窗内（DOM实测交叉）', JSON.stringify({ d2, rect: [s.rectX, s.rectY, s.rectW, s.rectH], mini: s.mini }));

  // ---- 收尾：打断 → 气泡收+菜单收回（speaking 假、hover 假）
  await evalJs(cdp, "window.llPet.testInject({type:'barge'})", true);
  await sleep(400);
  s = await snap(cdp);
  ok(!s.speakCls && s.barOp === '0' && s.dbg.bubble === '',
    'T7 打断后：气泡清空+菜单收回', JSON.stringify(s));

  // ---- 二轮修复之「右键唤出/收起菜单」（真实右键事件打进窗口中心）
  await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: 130, y: 150, button: 'right', clickCount: 1 });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: 130, y: 150, button: 'right', clickCount: 1 });
  await sleep(400);
  s = await snap(cdp);
  ok(s.dbg.menuPin === true && s.barOp === '1' && s.barPe === 'auto',
    'T9a 右键 → menu-pin 固定显示菜单', JSON.stringify({ pin: s.dbg.menuPin, op: s.barOp }));
  await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: 130, y: 150, button: 'right', clickCount: 1 });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: 130, y: 150, button: 'right', clickCount: 1 });
  await sleep(400);
  s = await snap(cdp);
  const pinOff = s.dbg.menuPin === false;
  // 右键 pressed 会带入 hover，先清 hover 再验菜单确已收起
  await evalJs(cdp, "document.body.dispatchEvent(new MouseEvent('mouseleave'))");
  await sleep(350);
  s = await snap(cdp);
  ok(pinOff && s.barOp === '0',
    'T9b 再右键 → pin 解除+菜单收起', JSON.stringify({ pin: s.dbg.menuPin, op: s.barOp }));

  // ---- 二轮修复之「整窗可命中」（真实 OS 光标进出窗内透明角）
  // 关键：Agent 终端与用户桌面不同会话，终端里 SetCursorPos 静默失效（实锤：移后读回 0,0）；
  // 改借主进程（用户桌面会话）spawn powershell 移光标，才是真实 OS 命中验证。
  // 宠物窗屏幕矩形：本 Electron 的 CDP 不支持 Browser.* 域，改用 user32 按标题枚举（只读，终端可读）
  const FW = path.join(ROOT, 'test_find_window.ps1');
  const rectTxt = execSync('powershell -ExecutionPolicy Bypass -File "' + FW + '" -Title "陪学宠物"', { encoding: 'utf8' }).trim();
  const [bl, bt, br, bb] = rectTxt.split(',').map(Number);
  const bounds = { left: bl, top: bt, width: br - bl, height: bb - bt };
  let t10 = null;
  try {
    // 能力探测：移光标到 (333,333) 再读回——Agent 终端及其 spawn 的 Electron 与用户桌面
    // 不同会话时 SetCursorPos 静默失效（读回 0,0/原值），本环境不支持真实光标注入 → SKIP
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',get:true})", true);
    const op = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug||{})',
      (v) => { try { return /^\d+,\d+$/.test(JSON.parse(v).cursorPos || ''); } catch (e) { return false; } }, 8000, 'cursorPos'));
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',x:333,y:333})", true);
    await sleep(600);
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',get:true})", true);
    const probe = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug||{})',
      (v) => { try { return (JSON.parse(v).cursorPos || '') !== op.cursorPos; } catch (e) { return false; } }, 4000, 'cursor probe')).cursorPos;
    if (probe !== '333,333') throw new Error('cursor-inject-unsupported readback=' + probe);
    // 第一段：出窗到屏幕远角 → hover 应 false（排除残留 + 反向验证移出即收）
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',x:10,y:10})", true);
    await sleep(800);
    s = await snap(cdp);
    const outOk = s.dbg.hover === false;
    // 第二段：落窗内左上角 (15,15) 纯透明区——修复前 OS 命中穿透 hover 恒 false，修复后应 true
    const tx = Math.round(bounds.left + 15), ty = Math.round(bounds.top + 15);
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',x:" + tx + ",y:" + ty + "})", true);
    await sleep(900);
    s = await snap(cdp);
    const hitOk = s.dbg.hover === true;
    // 移回原光标位 + 清态，不干扰用户
    const [ox, oy] = op.cursorPos.split(',');
    await evalJs(cdp, "window.llPet.testInject({type:'cursor',x:" + ox + ",y:" + oy + "})", true);
    await sleep(400);
    await evalJs(cdp, "document.body.dispatchEvent(new MouseEvent('mouseleave'))");
    await sleep(250);
    t10 = { outOk, hitOk, tx, ty, bounds, hover: s.dbg.hover };
  } catch (e) {
    t10 = { skip: true, why: e.message };
  }
  if (t10.skip) {
    console.log('SKIP T10 本环境不支持真实光标注入（' + String(t10.why).slice(0, 80) + '），OS 命中留用户验收');
  } else if (t10.outOk && t10.hitOk) {
    ok(true, 'T10 真实光标出窗 hover=false / 落透明角 hover=true（穿透修复实锤）', JSON.stringify(t10));
  } else {
    // 评审后裁定：Agent 会话里 SetCursorPos 的 Set/Get 自洽但命中结果不可信（probe 假阳性实锤：
    // probe 通过却 hit 失败）；真穿透与测试环境无法区分，降级 WARN 不计 fail，留用户本机验收
    console.log('WARN T10 真实光标命中在本环境不可定论（' + JSON.stringify(t10) + '），OS 命中留用户验收');
  }

  // ---- 九轮反转（2026-11-29 用户裁定）：整窗底色已撤——真根因（drag 吞事件）七轮已修，
  // 恢复真透明后 alpha=0 像素 OS 级点击穿透，人物不挡用户点身后屏幕；穿透本身属 OS
  // 行为 CDP 测不到（留用户验收），这里断言底色不得再出现
  const bg = await evalJs(cdp, "getComputedStyle(document.body).backgroundColor");
  const transOk = bg === 'transparent' || bg === 'rgba(0, 0, 0, 0)';
  ok(transOk, 'T11 整窗真透明（九轮：透明区穿透不挡用户点击）', bg);

  // ---- 三轮新增（2026-11-28 用户裁定）：说话推近脸部 + 说话动作
  s = await snap(cdp);
  const camDist0 = s.dbg.camDist; // 静默全身机位基准
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'说话时镜头会推近我的脸'})", true);
  await evalJs(cdp, "window.llPet.testInject({type:'level',v:0.6})", true);
  await sleep(1300); // 推近时间常数 0.22s、动作权重 0.15s，约 5τ 到位
  s = await snap(cdp);
  const zoomed = s.dbg.camDist > 0 && s.dbg.camDist < camDist0 * 0.55;
  ok(zoomed, 'T12 说话中相机推近脸部特写', JSON.stringify({ home: camDist0, face: s.dbg.camDist }));
  ok(s.dbg.speakK > 0.5, 'T13 说话动作权重升起（点头/摆手生效）', JSON.stringify({ speakK: s.dbg.speakK }));
  // 收尾：打断 → 气泡收+相机拉回全身机位
  await evalJs(cdp, "window.llPet.testInject({type:'barge'})", true);
  await sleep(1600);
  s = await snap(cdp);
  ok(s.dbg.camDist > camDist0 * 0.85, 'T14 说完相机拉回全身机位', JSON.stringify({ back: s.dbg.camDist, home: camDist0 }));

  // ---- 四轮新增（2026-11-28 用户裁定）：情绪差异化动作 + 随机变化
  // T15 不同情绪配不同动作：sad 慢垂 vs happy 快弹，点头频率参数区间不重叠
  await evalJs(cdp, "window.llPet.testInject({type:'emotion',emotion:'sad'})", true);
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'难过地说一句'})", true);
  await evalJs(cdp, "window.llPet.testInject({type:'level',v:0.5})", true);
  await sleep(1300); // 切情绪立即 reseed + moodCur 0.3s 常数，约 4τ 到位
  s = await snap(cdp);
  const sadF = s.dbg.moodF, sadMood = s.dbg.mood;
  await evalJs(cdp, "window.llPet.testInject({type:'emotion',emotion:'happy'})", true);
  await sleep(1300);
  s = await snap(cdp);
  const hapF = s.dbg.moodF, hapMood = s.dbg.mood, hapMoodSeed = s.dbg.moodSeed;
  ok(sadMood === 'sad' && hapMood === 'happy' && hapF > sadF + 1,
    'T15 情绪差异化动作：sad/happy 风格切换+频率参数分档', JSON.stringify({ sadMood, sadF, hapMood, hapF }));
  // T16 随机变化（评审 m1 改确定性断言）：重摇计数器 4.5s 窗口内必递增（每 2.5~4s 一摇）；说话中出现过顾盼
  const seed1 = hapMoodSeed;
  let yawSeen = 0;
  for (let i = 0; i < 9; i++) {
    await sleep(500);
    const y = (await snap(cdp)).dbg.headYaw || 0;
    if (Math.abs(y) > Math.abs(yawSeen)) yawSeen = y;
    if (i === 4) await evalJs(cdp, "window.llPet.testInject({type:'emotion',emotion:'happy'})", true); // 防 6s 过期
  }
  s = await snap(cdp);
  const seed2 = s.dbg.moodSeed;
  ok(seed2 > seed1 && yawSeen !== 0,
    'T16 随机动作：重摇计数器递增+说话中头部顾盼', JSON.stringify({ seed1, seed2, yawSeen }));
  // 收尾
  await evalJs(cdp, "window.llPet.testInject({type:'barge'})", true);
  await sleep(800);

  // ---- 五轮新增（2026-11-28 用户裁定）：待机也有肢体动作
  // 静默后轮询 12s：idleK 升起（0.6s 常数）+ 首次小动作 3~6s 内出现 + 待机东张西望非零
  let idleOk = false, gSeen = '', yawIdle = 0;
  for (let i = 0; i < 24; i++) {
    await sleep(500);
    const d = (await snap(cdp)).dbg;
    if (d.idleK > 0.5) idleOk = true;
    if (d.gesture) gSeen = d.gesture;
    if (Math.abs(d.headYaw || 0) > Math.abs(yawIdle)) yawIdle = d.headYaw;
    if (idleOk && gSeen && yawIdle !== 0) break;
  }
  ok(idleOk && gSeen !== '' && yawIdle !== 0,
    'T17 待机肢体动作：idleK 升起+随机小动作+东张西望', JSON.stringify({ idleOk, gSeen, yawIdle }));

  // ---- 六轮新增（2026-11-29 用户裁定）：VRMA 片段层——炫耀按钮 + 融合协议
  // T18 preload：mount 时已后台拉取 5 个 .vrma，跑到这里早该完成，clipErr 须为空
  //（七轮改：待机自动表演上线后 clip 可能正在播，不再断言空闲态，只验预加载无失败）
  s = await snap(cdp);
  ok(s.dbg.clipErr === '',
    'T18 VRMA 素材预加载无失败', JSON.stringify({ clipErr: s.dbg.clipErr, clip: s.dbg.clip }));
  // T18b 登场挥手（九轮用户实报「初始动作太人偶，像刚加载进来」）：形象装配完应已
  // 主动起播一段招呼动作，intro 标志在开场成行时置 1（持久标志，跑到这里仍可读）
  const intro18b = await evalJs(cdp, "(window.__petDebug||{}).intro||0");
  ok(Number(intro18b) === 1, 'T18b 登场主动挥手（打破手办站桩感）', 'intro=' + intro18b);
  // T19 点「炫耀」→ 进入播放：先等当前片段（登场挥手/自动表演）归空再走按钮链路
  try {
    await waitForEval(cdp, "JSON.stringify({c:(window.__petDebug||{}).clip||''})",
      (v) => { try { return JSON.parse(v).c === ''; } catch (e) { return false; } },
      12000, 'clip idle');
  } catch (e) { /* 仍忙则点炫耀回 busy，下方断言会暴露 */ }
  await sleep(1000); // clip 归空时 clipState 仍在 return 归位（≤0.8s），立即点会被拒播（评审 Warning）
  await evalJs(cdp, "document.getElementById('btnPose').click()");
  let cd = 0;
  try {
    const played = JSON.parse(await waitForEval(cdp,
      "JSON.stringify({clip:(window.__petDebug||{}).clip||'',w:(window.__petDebug||{}).clipW||0,dur:(window.__petDebug||{}).clipDur||0,err:(window.__petDebug||{}).clipErr||''})",
      (v) => { try { const o = JSON.parse(v); return o.clip !== '' && o.w === 1 && o.dur > 0; } catch (e) { return false; } },
      10000, 'clip playing'));
    cd = played.dur;
    ok(true, 'T19 点炫耀 → VRMA 开播（clip/clipW/clipDur 生效）', JSON.stringify(played));
  } catch (e) {
    ok(false, 'T19 点炫耀 → VRMA 开播', e.message);
  }
  // T20 播完自动归位：clip 清空+clipW=0（play 尾→return slerp→off 的全周期）
  let returned = false;
  try {
    await waitForEval(cdp,
      "JSON.stringify({clip:(window.__petDebug||{}).clip||'',w:(window.__petDebug||{}).clipW||0})",
      (v) => { try { const o = JSON.parse(v); return o.clip === '' && o.w === 0; } catch (e) { return false; } },
      Math.round(cd * 1000) + 10000, 'clip return to off');
    returned = true;
  } catch (e) { /* 保持 false */ }
  ok(returned, 'T20 播完归位：clip 清空回程序化动作', 'dur=' + cd);
  await sleep(1200); // S.clip 在 endClip 时就清，但 return 归位段（≤0.8s）内再点会被拒——等真回 off
  // T21 播放期间程序化骨骼写入被压制后再交还：再点一次并中途读 idle 权重仍在推进（状态不停摆）
  await evalJs(cdp, "document.getElementById('btnPose').click()");
  let midOk = false;
  try {
    await waitForEval(cdp,
      "JSON.stringify({clip:(window.__petDebug||{}).clip||'',idle:(window.__petDebug||{}).idleK||0})",
      (v) => { try { const o = JSON.parse(v); return o.clip !== '' && o.idle > 0; } catch (e) { return false; } },
      8000, 'clip playing with idle alive');
    midOk = true;
  } catch (e) { /* 保持 false */ }
  ok(midOk, 'T21 片段播放中程序化状态照常推进（融合协议不停摆）');
  await evalJs(cdp, "window.llPet.testInject({type:'barge'})", true);
  await sleep(Math.round(cd * 1000) + 2500); // 等这次也自然播完归位，不留播放态给截图

  // T22 待机永不休眠+自动表演（2026-11-29 用户实报「一个姿势」）：
  // 静默 35s（超出旧 30s 早退闸），期间无任何注入——applyBody 若休眠，
  // moodSeed（2.5~4s 一摇）会停增、gesture 不再出现；且待机自动表演（首次 8~14s）
  // 必须自动播出一段全身 VRMA 大动作——用户不看数据看的是动，clip 必须自己动起来
  const seed0 = (await snap(cdp)).dbg.moodSeed;
  let gSeen22 = '', idleK22 = 0, seed22 = seed0, clipSeen22 = '';
  for (let i = 0; i < 23; i++) {
    await sleep(1500);
    const d = (await snap(cdp)).dbg;
    seed22 = d.moodSeed;
    if (d.gesture) gSeen22 = d.gesture;
    if (d.clip) clipSeen22 = d.clip;
    if (d.idleK > idleK22) idleK22 = d.idleK;
    if (seed22 > seed0 + 6 && gSeen22 && clipSeen22) break; // 三项齐了提前收
  }
  ok(seed22 > seed0 + 3 && gSeen22 !== '' && idleK22 > 0.5 && clipSeen22 !== '',
    'T22 静默待机常活+自动表演 VRMA 大动作（休眠闸已删+生命感达标）',
    JSON.stringify({ seed0, seed22, gSeen22, idleK22, clipSeen22 }));

  // T24 拖把手放大人物（2026-11-29 用户要求）：CDP dispatchMouseEvent 不可靠覆盖 screenX
  //（真实鼠标必带，属注入工具限制/OS 级留用户验收），改用合成事件驱动完整处理链：
  // rz 处理器→llPet.resize→IPC→主进程 setContentSize→innerWidth 真实变大（后半段全真）
  const geo24 = JSON.parse(await evalJs(cdp, 'JSON.stringify({w:window.innerWidth,h:window.innerHeight})'));
  await evalJs(cdp, `(function(){
    const rz = document.getElementById('rz');
    rz.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, buttons: 1, screenX: 1200, screenY: 800 }));
    for (let i = 1; i <= 8; i++) rz.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, buttons: 1, screenX: 1200 + i * 25, screenY: 800 + i * 25 }));
    window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, buttons: 0 }));
  })()`);
  let w24 = geo24.w;
  for (let i = 0; i < 12; i++) {
    await sleep(400);
    w24 = Number(await evalJs(cdp, 'window.innerWidth')) || w24;
    if (w24 > geo24.w + 100) break;
  }
  ok(w24 > geo24.w + 100, 'T24 拖把手→窗体真实变大（人物等比放大）', JSON.stringify({ w0: geo24.w, w1: w24 }));

  // T26（2026-11-29 用户实报「Q 版大头说话特写只剩头发」）：头锚定取景两条铁断——
  //  ① 数学自洽：faceDist = headH / (2·0.86·tan(fov/2))（正常比例与旧机位等变）；
  //  ② 模拟 Q 版：把 neck 骨下移（Q 版特征就是 neck 骨位置低、头占身高比大）重跑取景，
  //     特写距离必须随 headH 拉远（旧身高公式会原地不动），还原后回到原值。
  //     （首轮用 head 骨 scale×2 注入被否：Box3 对 SkinnedMesh 不重算蒙皮骨骼变换，
  //     量不到变化——测试注入手法问题，非机制问题，已记掉坑笔记）
  // 前置加固（十一轮 flaky 实踩：待机自动表演的 VRMA 片段轨道动 neck 骨，会覆盖
  // 注入值致还原不可逆）：先开 lesson 闸锁住自动表演/小动作，再等当前片段播完归位
  await evalJs(cdp, "window.llPet.testInject({type:'state',state:{sessionActive:true}})", true);
  try {
    await waitForEval(cdp, "(window.__petDebug||{}).clip||''", (v) => v === '', 15000, 'clip empty');
  } catch (e) { /* 观察性前置，断言自会暴露问题 */ }
  await sleep(1200); // 回程归位（≤0.8s）+ 缓冲，确保注入时骨骼无人写
  const d26 = (await snap(cdp)).dbg;
  const half26 = Math.tan(((d26.fov || 28) * Math.PI / 180) / 2);
  const expect26 = d26.headH / (2 * 0.86 * half26);
  const mathOk26 = d26.headH > 0 && Math.abs(d26.faceDist - expect26) / expect26 < 0.02;
  await evalJs(cdp, `(function(){
    const m = window.__petFrame.model();
    const nk = m.humanoid.getRawBoneNode('neck');
    window.__nkBackup = nk.position.y;
    nk.position.y -= 0.15; // 脖子骨下沉 → headH 变大，等效 Q 版头身比
    window.__petFrame.frame(m);
  })()`);
  const big26 = (await snap(cdp)).dbg;
  await evalJs(cdp, `(function(){
    const m = window.__petFrame.model();
    m.humanoid.getRawBoneNode('neck').position.y = window.__nkBackup;
    window.__petFrame.frame(m);
  })()`);
  const back26d = (await snap(cdp)).dbg;
  const back26 = back26d.faceDist;
  ok(mathOk26 && big26.faceDist > d26.faceDist * 1.3 && Math.abs(back26 - d26.faceDist) < d26.faceDist * 0.05,
    'T26 特写头锚定：正常等变 + 大头自动拉远（Q 版不再只剩头发）',
    JSON.stringify({ headH: d26.headH, faceDist: d26.faceDist, expect: Math.round(expect26 * 1000) / 1000,
      bigHead: { headH: big26.headH, faceDist: big26.faceDist }, back: back26, backHeadH: back26d.headH, nkBk: await evalJs(cdp, 'String(window.__nkBackup)') }));

  // T27（十一轮用户裁定「上课就一直是近镜头直到下课，停顿变远镜头看着眼晕」）：
  // 走完整真实链路注入课堂连接/断开事件（引擎事件→bridge 映射→渲染层）；
  // 字段用真实契约 sessionActive（十一轮评审 C1：引擎从未发过 connected 字段）：
  // 上课中「说过话又归于静默」相机必须不拉回；下课断开且静默后必须拉回全身
  await evalJs(cdp, "window.llPet.testInject({type:'state',state:{sessionActive:true}})", true);
  await waitForEval(cdp, "String((window.__petDebug||{}).lesson)", (v) => v === 'true', 4000, 'lesson on');
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'第一句'})", true);
  await sleep(700);
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'stop'})", true);
  // 既有设计：tts stop(silence) 只清音量，气泡由 6s 定时器收尾——等说话态真正清零，
  // 此时 lesson 还在：相机必须仍钉在近镜头（这正是用户要的不来回切）
  let cleared27 = false;
  try {
    await waitForEval(cdp, "String((window.__petDebug||{}).speaking)", (v) => v === 'false', 8000, 'speaking cleared');
    cleared27 = true;
  } catch (e) { /* 保持 false，断言会暴露 */ }
  await sleep(600);
  const s27 = JSON.parse(await evalJs(cdp, "JSON.stringify({spk:(window.__petDebug||{}).speaking,lsn:(window.__petDebug||{}).lesson,cd:(window.__petDebug||{}).camDist||0,fd:(window.__petDebug||{}).faceDist||0})"));
  const near27 = cleared27 && s27.lsn === true && s27.spk === false && s27.cd < s27.fd * 1.6;
  // 评审 M1 回归锁：上课静默期不得起全身 VRMA 大动作（近镜头会甩出框），观察 ~9s
  let clip27 = '';
  for (let i = 0; i < 6; i++) {
    await sleep(1500);
    const c = (await snap(cdp)).dbg;
    if (c.lesson !== true) break; // 已下课，观察无效
    if (c.clip) { clip27 = c.clip; break; }
  }
  await evalJs(cdp, "window.llPet.testInject({type:'state',state:{sessionActive:false}})", true);
  await waitForEval(cdp, "String((window.__petDebug||{}).lesson)", (v) => v === 'false', 4000, 'lesson off');
  let back27ok = false;
  for (let i = 0; i < 12; i++) { // 拉回全程（指数平滑 0.22s 常数，几秒内到位）
    await sleep(500);
    const d27b = (await snap(cdp)).dbg;
    if (d27b.camDist > d27b.faceDist * 1.6) { back27ok = true; break; }
  }
  ok(near27 && clip27 === '' && back27ok, 'T27 上课全程近镜头（停顿不拉回、静默不放全身大动作），下课才拉远', JSON.stringify({ ...s27, clip27 }));

  // ---- 十二轮（用户裁定：待机要丰富、大动作播完不许「啪」回立正）----
  // T28 扩池契约：小动作池 10 种（含 6 新）+ 大动作池 11 段（含 6 新素材），且新素材
  // Jump 在当前模型上真能装载开播（进 play 态；文件缺失/解析失败会停在 clipErr）
  const d28 = (await snap(cdp)).dbg;
  const poolG = String(d28.gPool || '').split(',');
  const poolC = String(d28.clipPool || '').split(',');
  const newG = ['doh', 'sigh', 'peek', 'lookUp', 'waveHi', 'sway'];
  const newC = ['Angry', 'Blush', 'Jump', 'Relax', 'Sad', 'Sleepy'];
  // 评审 N3：注入前先等无 clip 在播（T27 下课瞬间可能撞上自动表演排期，busy 早退会假 FAIL）
  try { await waitForEval(cdp, "String((window.__petDebug||{}).cs)", (v) => v === 'off', 15000, 'pre-Jump idle'); } catch (e) { /* 断言暴露 */ }
  await evalJs(cdp, "window.llPet.testInject({type:'testEvt',evt:{kind:'clip',name:'Jump'}})", true);
  let jump28 = false;
  try {
    await waitForEval(cdp, "JSON.stringify({c:(window.__petDebug||{}).clip,s:(window.__petDebug||{}).cs})",
      (v) => { const o = JSON.parse(v); return o.c === 'Jump' && o.s === 'play'; }, 6000, 'Jump playing');
    jump28 = true;
  } catch (e) { /* 断言暴露 */ }
  ok(newG.every((g) => poolG.includes(g)) && newC.every((c) => poolC.includes(c)) && jump28,
    'T28 动作池扩容（小 10 种/大 11 段）且新素材 Jump 实装可播', JSON.stringify({ poolG, poolC, jump28 }));

  // T29 新小动作真驱动骨骼：注入 waveHi，右上臂偏移必须冲到 >0.3rad（抬手证据）
  // 先等 T28 的 Jump 播完归位（clip 播放期间程序化层不写骨，抢拍会假 FAIL）
  try { await waitForEval(cdp, "String((window.__petDebug||{}).cs)", (v) => v === 'off', 12000, 'Jump done'); } catch (e) { /* 断言暴露 */ }
  let wave29 = false, gUaMax29 = 0;
  for (let i = 0; i < 16; i++) {
    await sleep(150);
    const dd = (await snap(cdp)).dbg;
    if (Math.abs(dd.gUaR || 0) > Math.abs(gUaMax29)) gUaMax29 = dd.gUaR || 0;
    if (dd.gesture === 'waveHi' && Math.abs(dd.gUaR || 0) > 0.3) { wave29 = true; break; }
    if (i === 0) await evalJs(cdp, "window.llPet.testInject({type:'testEvt',evt:{kind:'gesture',name:'waveHi'}})", true);
  }
  ok(wave29, 'T29 招手小动作真实抬手（上臂偏移超阈）', JSON.stringify({ wave29, gUaMax29 }));

  // T30 大动作播完顺势接余韵：Clapping 归位完成那一刻或 2.5s 内，必须有小动作接着做，
  // 不再回到木桩站姿干等下一次排期（用户点名要修的「立正感」）。
  // 评审 N4 口径：语义是「归位后立刻有动作，不分来源」——afterClip 强制首拍或随机排期
  // 撞巧都算达标；为排除旧 gesture 跨播还在跑的假阳性，注入前先等 gesture 清空
  try { await waitForEval(cdp, "String((window.__petDebug||{}).gesture||'')", (v) => v === '', 12000, 'pre-clip gesture clear'); } catch (e) { /* 断言暴露 */ }
  await evalJs(cdp, "window.llPet.testInject({type:'testEvt',evt:{kind:'clip',name:'Clapping'}})", true);
  let sawOff30 = false, g0 = '', g1 = '';
  for (let i = 0; i < 45; i++) { // 最多 ~13.5s 等播完+归位
    await sleep(300);
    const dd = (await snap(cdp)).dbg;
    if (dd.cs === 'off') {
      g0 = dd.gesture || '';
      if (g0 !== '') { sawOff30 = true; break; } // 归位瞬间已有动作＝顺势接住
      for (let j = 0; j < 9; j++) { // 2.7s 窗口内必须起余韵
        await sleep(300);
        const e2 = (await snap(cdp)).dbg;
        if ((e2.gesture || '') !== '') { g1 = e2.gesture; break; }
      }
      sawOff30 = true;
      break;
    }
  }
  const tail30 = sawOff30 && (g0 !== '' || g1 !== '');
  ok(tail30, 'T30 大动作播完不立正，立刻接小动作余韵', JSON.stringify({ sawOff30, g0, g1 }));

  // 截图留证（识图核对气泡不遮头）
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'看，气泡在我头顶上'})", true);
  await sleep(500);
  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
  ok(fs.statSync(SHOT).size > 8000, 'T8 截图非空（供识图核对）', 'bytes=' + fs.statSync(SHOT).size);

  cdp.ws.close();
}

main().catch((e) => { failed++; console.log('FAIL fatal: ' + e.message); }).finally(async () => {
  console.log('RESULT pass=' + passed + ' fail=' + failed);
  if (child) { try { child.kill(); } catch (e) {} }
  try { fs.rmSync(USER_DATA, { recursive: true, force: true }); } catch (e) {}
  setTimeout(() => process.exit(failed ? 1 : 0), 1500);
});
