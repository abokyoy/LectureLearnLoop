'use strict';
/**
 * 桌面宠物端到端验证（真实 Electron + CDP，2026-11-28）。
 *   node desktop/pet_e2e.js
 * 隔离：独立 --user-data-dir（不污染正式数据）+ LL_PET_TEST=1（开 test-inject 双闸）。
 * 断言全部来自渲染层数值态 window.__petDebug 与主进程 pet_debug.log；
 * 截图 pet_e2e_shot.png 供识图核对（透明窗是否正常渲染、有无黑矩形）。
 * 退出码 0=全过；任何一步失败即非 0 并打印现场。
 */
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

const wsMod = require('ws');
const ROOT = __dirname;                       // desktop/
const CDP_PORT = 9223;
const ELECTRON = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const USER_DATA = path.join(os.tmpdir(), 'pet-e2e-profile-' + Date.now());
const SHOT = path.join(ROOT, '..', '_tmp_review', 'pet_e2e_shot.png');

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
    } catch (e) { /* CDP 还没起来 */ }
    await sleep(500);
  }
  return null;
}

/** 极简 CDP 客户端：单连接、自增 id、按 id 配响应 */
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
  const r = await cdp.send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: !!awaitIt,
  });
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

let child = null;
async function main() {
  if (!fs.existsSync(ELECTRON)) throw new Error('electron 不存在: ' + ELECTRON);
  fs.mkdirSync(USER_DATA, { recursive: true });
  // Live2D 条件段预备（2026-11-29 用户裁定素材自备）：LL_PET_L2D_MODEL 指向含
  // *.model3.json 的模型目录时，预置进测试档案 pets/l2d_e2e；未设则下方整段 SKIP。
  let l2dSeeded = false;
  const l2dSrc = process.env.LL_PET_L2D_MODEL || '';
  if (l2dSrc && fs.existsSync(l2dSrc)) {
    try {
      const dstDir = path.join(USER_DATA, 'pets', 'l2d_e2e');
      fs.mkdirSync(path.dirname(dstDir), { recursive: true });
      fs.cpSync(l2dSrc, dstDir, { recursive: true });
      l2dSeeded = true;
    } catch (e) { console.log('[live2d seed fail] ' + e.message); }
  }
  child = spawn(ELECTRON, [ROOT, '--remote-debugging-port=' + CDP_PORT, '--user-data-dir=' + USER_DATA], {
    env: Object.assign({}, process.env, { LL_PET_TEST: '1', ELECTRON_ENABLE_LOGGING: '' }),
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stderrBuf = '';
  child.stdout.on('data', () => {});
  child.stderr.on('data', (b) => { stderrBuf += b.toString(); if (stderrBuf.length > 20000) stderrBuf = stderrBuf.slice(-10000); });
  child.on('exit', (code) => console.log('[electron exit] code=' + code));

  // 1) 宠物窗 target 出现
  const target = await waitForPetTarget(45000);
  ok(!!target, 'T1 宠物窗以 pet://local/pet.html 加载', stderrBuf.slice(-200));
  if (!target) throw new Error('no pet target');

  const cdp = await connectCdp(target.webSocketDebuggerUrl);

  // 2) VRM 加载完成 + 用的是内置默认形象
  let dbg = await waitForEval(cdp, 'JSON.stringify(window.__petDebug||{})',
    (v) => { try { return JSON.parse(v).ready === true; } catch (e) { return false; } }, 60000, 'ready');
  dbg = JSON.parse(dbg);
  ok(dbg.ready === true, 'T2 首个形象加载完成 ready');
  ok(/pet_default\.vrm$/.test(dbg.model || ''), 'T3 默认形象生效', dbg.model);

  // 3) 情绪注入 → 表情（含云端 emoji 前缀形态）
  await evalJs(cdp, "window.llPet.testInject({type:'emotion',emotion:'\\u{1F60A}happy'})", true);
  dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).expr === 'happy'; } catch (e) { return false; } }, 8000, 'expr happy'));
  ok(dbg.expr === 'happy' && dbg.exprW === 1, 'T4 emotion 😊happy → 表情 happy 满权重', JSON.stringify(dbg));

  // 4) 逐句字幕 → 气泡
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'sentence',text:'这道题我们换一个思路来看'})", true);
  dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).bubble.length > 0; } catch (e) { return false; } }, 8000, 'bubble'));
  ok(dbg.bubble === '这道题我们换一个思路来看', 'T5 tts sentence → 气泡文本一致', dbg.bubble);

  // 5b) 音量注入 → 口型张开（attack 0.04s，300ms 后应接近满幅）
  await evalJs(cdp, "window.llPet.testInject({type:'level',v:1})", true);
  await sleep(350);
  dbg = JSON.parse(await evalJs(cdp, 'JSON.stringify(window.__petDebug)'));
  ok(dbg.jaw > 0.5, 'T5b level=1 → jaw 张开', 'jaw=' + dbg.jaw);
  // 5c) tts 停止 → 嘴闭合（release 0.16s，800ms 后归零）
  await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'stop'})", true);
  await sleep(800);
  dbg = JSON.parse(await evalJs(cdp, 'JSON.stringify(window.__petDebug)'));
  ok(dbg.jaw < 0.05, 'T5c tts stop → jaw 闭合', 'jaw=' + dbg.jaw);

  // 5) 打断 → 收气泡闭嘴回中性
  await evalJs(cdp, "window.llPet.testInject({type:'barge'})", true);
  dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { const s = JSON.parse(v); return s.bubble === '' && s.expr === 'neutral' && s.jaw < 0.01; } catch (e) { return false; } }, 8000, 'barge reset'));
  ok(dbg.bubble === '' && dbg.expr === 'neutral' && dbg.jaw < 0.01, 'T6 barge → 气泡清空+回中性+嘴闭合中', JSON.stringify(dbg));

  // 6) 停靠/悬浮切换往返
  await evalJs(cdp, "window.llPet.setMode('float')", true);
  await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).mode === 'float'; } catch (e) { return false; } }, 8000, 'mode float');
  await evalJs(cdp, "window.llPet.setMode('dock')", true);
  dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
    (v) => { try { return JSON.parse(v).mode === 'dock'; } catch (e) { return false; } }, 8000, 'mode dock'));
  ok(dbg.mode === 'dock', 'T7 悬浮↔停靠切换状态同步');

  // 8) 形象列表 + 不存在形象的激活拒绝（坏输入不炸）
  // 库契约（九轮 Live2D 起）：models 是 [{id,kind}] 对象数组，断言按 id 归一化匹配
  const list = await evalJs(cdp, 'window.llPet.list()', true);
  const ids8 = ((list && list.models) || []).map((m) => (m && m.id) || m);
  ok(list && Array.isArray(list.models) && ids8.indexOf('pet_default.vrm') !== -1 && list.active === 'pet_default.vrm',
    'T8 形象库列表与激活项', JSON.stringify(list));
  const bad = await evalJs(cdp, "window.llPet.activate('nope_not_exist.vrm')", true);
  ok(bad && bad.ok === false, 'T9 激活不存在形象被拒绝', JSON.stringify(bad));

  // 10) 截图：透明窗渲染证据（文件大小启发 + 人工识图）
  await sleep(800);
  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
  const sz = fs.statSync(SHOT).size;
  ok(sz > 8000, 'T10 截图非空（有内容渲染）', 'bytes=' + sz);

  // 11) 主进程状态日志核对
  const logf = path.join(USER_DATA, 'pet_debug.log');
  const logTxt = fs.existsSync(logf) ? fs.readFileSync(logf, 'utf8') : '';
  ok(/windowOpen/.test(logTxt), 'T11 pet_debug.log 有 windowOpen', logTxt.slice(-300));
  ok(logTxt.indexOf('gpuStatus') !== -1 && logTxt.indexOf('pushInitFail') === -1, 'T12 GPU 状态已记录且无推送失败');

  // 13) Live2D 条件段：同一套 __petDebug 契约验双引擎共存/切换/口型/表情
  if (!l2dSeeded) {
    console.log("SKIP T13-T18 live2d（无素材；设 LL_PET_L2D_MODEL=<含 model3.json 的目录> 启用）");
  } else {
    const list2 = await evalJs(cdp, 'window.llPet.list()', true);
    const lm = ((list2 && list2.models) || []).find((x) => x && x.id === 'l2d_e2e');
    ok(lm && lm.kind === 'live2d', 'T13 Live2D 形象入库 kind=live2d', JSON.stringify(list2).slice(0, 300));
    const act = await evalJs(cdp, "window.llPet.activate('l2d_e2e')", true);
    ok(act && act.ok !== false, 'T14 Live2D 激活不被拒', JSON.stringify(act).slice(0, 200));
    dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
      (v) => { try { const s = JSON.parse(v); return s.engine === 'live2d' && s.ready === true; } catch (e) { return false; } }, 30000, 'l2d ready'));
    ok(dbg.engine === 'live2d' && !!dbg.l2dInfo, 'T15 Live2D 引擎 ready 且映射信息可观测',
      JSON.stringify(dbg.l2dInfo || {}).slice(0, 240));
    await evalJs(cdp, "window.llPet.testInject({type:'emotion',emotion:'happy'})", true);
    dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
      (v) => { try { const s = JSON.parse(v); return s.expr === 'happy' && s.exprW === 1; } catch (e) { return false; } }, 8000, 'l2d expr'));
    ok(dbg.expr === 'happy' && dbg.exprW === 1, 'T16 Live2D 情绪注入到达表情层（A轨命中 ' +
      (((dbg.l2dInfo && dbg.l2dInfo.matched) || 0)) + '/5）', JSON.stringify(dbg).slice(0, 200));
    await evalJs(cdp, "window.llPet.testInject({type:'level',v:1})", true);
    await sleep(350);
    dbg = JSON.parse(await evalJs(cdp, 'JSON.stringify(window.__petDebug)'));
    ok(dbg.jaw > 0.5, 'T17 Live2D level=1 → jaw 张开', 'jaw=' + dbg.jaw);
    await evalJs(cdp, "window.llPet.testInject({type:'tts',state:'stop'})", true);
    await evalJs(cdp, "window.llPet.activate('pet_default.vrm')", true);
    dbg = JSON.parse(await waitForEval(cdp, 'JSON.stringify(window.__petDebug)',
      (v) => { try { const s = JSON.parse(v); return s.engine === 'vrm' && s.ready === true && /pet_default/.test(s.model || ''); } catch (e) { return false; } }, 30000, 'back vrm'));
    ok(dbg.engine === 'vrm' && dbg.ready === true, 'T18 Live2D→VRM 引擎切回正常', dbg.model);
  }

  cdp.ws.close();
}

main().catch((e) => { failed++; console.log('FAIL fatal: ' + e.message); }).finally(async () => {
  console.log('RESULT pass=' + passed + ' fail=' + failed);
  if (child) { try { child.kill(); } catch (e) {} }
  // 测试档案目录清理（失败不影响结论）
  try { fs.rmSync(USER_DATA, { recursive: true, force: true }); } catch (e) {}
  setTimeout(() => process.exit(failed ? 1 : 0), 1500);
});
