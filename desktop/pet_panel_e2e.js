'use strict';
/**
 * 设置页「桌面宠物」区块端到端验证（真实 Electron + CDP，2026-11-28）。
 *   node desktop/pet_panel_e2e.js
 * 覆盖用户新入口链路：主窗 llPetCtl → 主进程 pet:ctl（sender=主窗闸）→ PetBridge.control。
 * 隔离：一次性测试账号（不碰 aboykoy 正式数据）+ 独立 --user-data-dir。
 * 断言全部来自 CDP 真实 DOM/桥返回值与 /json target 列表；截图供识图核对。
 * 退出码 0=全过。
 */
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');
const crypto = require('crypto');

const wsMod = require('ws');
const ROOT = __dirname;                       // desktop/
const CDP_PORT = 9224;
const SERVER = process.env.LL_SERVER || 'http://127.0.0.1:9992';
const ELECTRON = path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron.exe');
const USER_DATA = path.join(os.tmpdir(), 'pet-panel-e2e-' + Date.now());
const SHOT = path.join(ROOT, '..', '_tmp_review', 'pet_panel_e2e_shot.png');
const USER = 'petpanel_' + crypto.randomBytes(3).toString('hex');
const PWD = 'test123456';

let passed = 0, failed = 0;
function ok(cond, name, extra) {
  if (cond) { passed++; console.log('PASS ' + name); }
  else { failed++; console.log('FAIL ' + name + (extra ? ' | ' + String(extra).slice(0, 300) : '')); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function httpJson(url, body) {
  const res = await fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return res.json().catch(() => null);
}
async function getTargets() {
  const res = await fetch('http://127.0.0.1:' + CDP_PORT + '/json');
  return res.json();
}
async function waitForTarget(pred, deadlineMs, label) {
  const t0 = Date.now();
  while (Date.now() - t0 < deadlineMs) {
    try {
      const hit = (await getTargets()).find(pred);
      if (hit) return hit;
    } catch (e) { /* CDP 未起 */ }
    await sleep(400);
  }
  return null;
}
async function targetGone(pred, deadlineMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < deadlineMs) {
    try {
      if (!(await getTargets()).some(pred)) return true;
    } catch (e) { return true; }
    await sleep(400);
  }
  return false;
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
    try { last = await evalJs(cdp, expression, true); } catch (e) { last = 'ERR:' + e.message; }
    if (pred(last)) return last;
    await sleep(300);
  }
  throw new Error('waitFor timeout: ' + label + ' last=' + JSON.stringify(last));
}

let child = null;
async function main() {
  if (!fs.existsSync(ELECTRON)) throw new Error('electron 不存在: ' + ELECTRON);

  // 0) 一次性测试账号（与 p10/p11 CDP 测试同法，不污染正式数据）
  const reg = await httpJson(SERVER + '/api/auth/register', { username: USER, password: PWD });
  const lg = await httpJson(SERVER + '/api/auth/login', { username: USER, password: PWD });
  const token = lg && lg.data && lg.data.token;
  ok(!!token, 'T0 测试账号注册+登录成功（' + USER + '）', JSON.stringify(reg) + JSON.stringify(lg));
  if (!token) throw new Error('no token');

  // 1) 起真实桌面版（独立档案；pet 首启自动开 dock 窗）
  fs.mkdirSync(USER_DATA, { recursive: true });
  child = spawn(ELECTRON, [ROOT, '--remote-debugging-port=' + CDP_PORT, '--user-data-dir=' + USER_DATA], {
    env: Object.assign({}, process.env, { LL_SERVER: SERVER }),
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stderrBuf = '';
  child.stdout.on('data', () => {});
  child.stderr.on('data', (b) => { stderrBuf += b.toString(); if (stderrBuf.length > 20000) stderrBuf = stderrBuf.slice(-10000); });
  child.on('exit', (code) => console.log('[electron exit] code=' + code));

  const isPet = (t) => t.type === 'page' && String(t.url).startsWith('pet://local/pet.html');
  const isMain = (t) => t.type === 'page' && String(t.url).startsWith(SERVER);

  const petT = await waitForTarget(isPet, 45000);
  ok(!!petT, 'T1 启动后宠物窗自动出现（自启默认开）', stderrBuf.slice(-200));

  const mainT = await waitForTarget(isMain, 45000);
  ok(!!mainT, 'T2 主窗已加载服务端页面');
  if (!mainT) throw new Error('no main target');
  const cdp = await connectCdp(mainT.webSocketDebuggerUrl);

  // 2) 登录态注入：主窗首屏因无 token 已被 base.html 闸到 /login（同源！）；
  //    等文档落在 SERVER 源且 ready 后再写（实测 target 刚出现时 evaluate 可能跑在 opaque 上下文，
  //    连读 localStorage 都抛 Access denied）。
  await waitForEval(cdp, "location.href", (v) => String(v).startsWith(SERVER), 20000, 'on server origin');
  await waitForEval(cdp, "document.readyState", (v) => v === 'complete', 20000, 'login doc ready');
  await evalJs(cdp, "localStorage.setItem('ll_token', " + JSON.stringify(token) + "); (localStorage.getItem('ll_token')||'').length");
  await cdp.send('Page.navigate', { url: SERVER + '/settings' });
  await waitForEval(cdp, "!!document.getElementById('pet-show-btn')", (v) => v === true, 40000, 'settings page');
  // 等宠物面板脚本真初始化完（renderPet 把「检查中…」刷成实际状态）再断言
  await waitForEval(cdp, "document.getElementById('pet-state').textContent", (v) => v && v !== '检查中…', 15000, 'pet panel init');

  // 3) 区块渲染：桌面版应显示控件、不显示网页版提示
  const render = JSON.parse(await evalJs(cdp, `JSON.stringify({
    controls: !document.getElementById('pet-controls').classList.contains('hidden'),
    webHint: !document.getElementById('pet-web-hint').classList.contains('hidden'),
    state: document.getElementById('pet-state').textContent,
    hasBridge: !!window.llPetCtl,
    showDis: document.getElementById('pet-show-btn').disabled,
    hideDis: document.getElementById('pet-hide-btn').disabled,
  })`));
  ok(render.hasBridge && render.controls && !render.webHint, 'T3 设置页宠物区块按桌面版渲染（控件可见/网页提示隐藏）', JSON.stringify(render));
  ok(/贴在主窗口右下角/.test(render.state) && render.showDis && !render.hideDis, 'T4 初始状态=停靠且按钮禁用态正确', render.state);

  // 4) 收起 → 宠物窗消失 → 状态文案更新
  await evalJs(cdp, "document.getElementById('pet-hide-btn').click()");
  const gone = await targetGone(isPet, 15000);
  ok(gone, 'T5 点「收起宠物」后宠物窗真实销毁');
  let st = await waitForEval(cdp, "window.llPetCtl.status()", (v) => v && v.open === false, 10000, 'status closed');
  ok(st.ok === true && st.open === false, 'T6 llPetCtl.status 报告已收起', JSON.stringify(st));
  const showTxt = await waitForEval(cdp, "document.getElementById('pet-state').textContent", (v) => /已收起/.test(String(v)), 8000, 'state text');
  ok(/已收起/.test(showTxt), 'T7 收起后状态文案同步', showTxt);

  // 5) 唤出 → 宠物窗回来
  await evalJs(cdp, "document.getElementById('pet-show-btn').click()");
  const petT2 = await waitForTarget(isPet, 20000);
  ok(!!petT2, 'T8 点「唤出宠物」后宠物窗重新出现');
  st = await waitForEval(cdp, "window.llPetCtl.status()", (v) => v && v.open === true, 10000, 'status open');
  ok(st.open === true, 'T9 status 报告已唤出', JSON.stringify(st));

  // 6) 悬浮开关 → 宠物窗 mode 同步（跨窗验证事件链）
  await evalJs(cdp, "var c=document.getElementById('pet-float'); if(!c.checked) c.click(); 'toggled'");
  const pcdp = await connectCdp(petT2.webSocketDebuggerUrl);
  await waitForEval(pcdp, "JSON.stringify(window.__petDebug||{})", (v) => { try { return JSON.parse(v).mode === 'float'; } catch (e) { return false; } }, 10000, 'pet float mode');
  ok(true, 'T10 勾选「桌面悬浮」→ 宠物窗切 float（渲染层实测）');
  // 反向闸门：宠物窗调用主窗专用 llPetCtl 必须被主进程拒绝（null）
  const cross = await evalJs(pcdp, "window.llPetCtl ? window.llPetCtl.status() : 'nobridge'", true);
  ok(cross === null || cross === 'nobridge', 'T11 宠物窗越窗调用 pet:ctl 被闸门拒绝', JSON.stringify(cross));
  pcdp.ws.close();
  await evalJs(cdp, "var c=document.getElementById('pet-float'); if(c.checked) c.click(); 'dock-back'");

  // 7) 开机自启开关落盘（独立档案 pet_config.json）
  await evalJs(cdp, "var c=document.getElementById('pet-boot'); if(c.checked) c.click(); 'boot-off'");
  await sleep(800);
  const cfgFile = path.join(USER_DATA, 'pet_config.json');
  const cfg = fs.existsSync(cfgFile) ? JSON.parse(fs.readFileSync(cfgFile, 'utf8')) : {};
  ok(cfg.enabled === false, 'T12 关闭自启写入 pet_config.json(enabled=false)', JSON.stringify(cfg));

  // 8) 设置页宠物卡截图（识图核对）：先滚进视口再取 rect（clip 坐标必须在视口内）
  await evalJs(cdp, "document.querySelector('[data-st-page=settings] .cl-card:nth-last-child(2)').scrollIntoView({block:'center'}); 'ok'");
  await sleep(600);
  const rect = await evalJs(cdp, `(function(){var el=document.querySelector('[data-st-page="settings"] .cl-card:nth-last-child(2)');var r=el.getBoundingClientRect();return JSON.stringify({x:r.x,y:r.y,w:r.width,h:r.height});})()`);
  const rb = JSON.parse(rect);
  const shot = await cdp.send('Page.captureScreenshot', {
    format: 'png',
    clip: { x: rb.x, y: Math.max(0, rb.y - 8), width: rb.w, height: rb.h + 16, scale: 1 },
  });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
  ok(fs.statSync(SHOT).size > 8000, 'T13 设置页宠物卡截图落盘（非空）', SHOT);

  cdp.ws.close();
}

main().catch((e) => { failed++; console.log('FAIL fatal: ' + e.message); }).finally(async () => {
  console.log('RESULT pass=' + passed + ' fail=' + failed);
  if (child) { try { child.kill(); } catch (e) {} }
  try { fs.rmSync(USER_DATA, { recursive: true, force: true }); } catch (e) {}
  setTimeout(() => process.exit(failed ? 1 : 0), 1500);
});
