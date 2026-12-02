'use strict';
// v0.2.9 包体冒烟：验证对象是 dist\win-unpacked\LectureLearnLoop.exe 本体
// 断言：T1 宠物窗自动弹出(pet:// target) T2 主窗 llPetCtl 桥在位 T3 status 往返 open=true T4 hide 后窗销毁 T5 show(force) 找回
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');
const crypto = require('crypto');
const wsMod = require('e:\\LLM\\LectureLearnLoop\\desktop\\node_modules\\ws');
const EXE = 'e:\\LLM\\LectureLearnLoop\\dist\\win-unpacked\\LectureLearnLoop.exe';
const CDP_PORT = 9226;
const SERVER = 'http://127.0.0.1:9992';
const USER_DATA = path.join(os.tmpdir(), 'pet-pkg-smoke-' + Date.now());
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
function assert(name, cond, extra) {
  results.push((cond ? 'PASS ' : 'FAIL ') + name + (extra ? ' | ' + extra : ''));
  return cond;
}
function connectCdp(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new wsMod(wsUrl);
    let seq = 0; const pending = new Map();
    ws.on('message', (b) => { const m = JSON.parse(b.toString()); if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(m.error.message)) : p.res(m.result); } });
    ws.on('open', () => resolve({ send: (method, params) => new Promise((res, rej) => { const id = ++seq; pending.set(id, { res, rej }); ws.send(JSON.stringify({ id, method, params: params || {} })); setTimeout(() => { if (pending.has(id)) { pending.delete(id); rej(new Error('timeout ' + method)); } }, 12000); }), ws }));
    ws.on('error', reject);
  });
}
async function targets() {
  try { return await (await fetch('http://127.0.0.1:' + CDP_PORT + '/json')).json(); } catch (e) { return []; }
}
(async () => {
  // 一次性测试账号（不污染正式数据）
  const UNAME = 'pkgs9_' + crypto.randomBytes(3).toString('hex');
  await fetch(SERVER + '/api/auth/register', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: UNAME, password: 'test123456' }) }).catch(() => null);
  const lg = await (await fetch(SERVER + '/api/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: UNAME, password: 'test123456' }) })).json().catch(() => null);
  const token = lg && lg.data && lg.data.token;
  if (!token) { assert('前置:登录拿token', false); return finish(); }
  fs.mkdirSync(USER_DATA, { recursive: true });
  // LL_PET_TEST=1：T11 的引擎事件注入（test-inject 双闸之一）需要，否则主进程一律 test off 拒绝
  const child = spawn(EXE, ['--remote-debugging-port=' + CDP_PORT, '--user-data-dir=' + USER_DATA], { env: Object.assign({}, process.env, { LL_SERVER: SERVER, LL_PET_TEST: '1' }), stdio: 'ignore' });
  try {
    // T1 宠物窗自动弹出
    let petT = null;
    for (let i = 0; i < 20 && !petT; i++) { await sleep(1000); petT = (await targets()).find((t) => String(t.url).startsWith('pet://')); }
    assert('T1 包体宠物窗自启', !!petT, petT ? petT.url.slice(0, 40) : 'no pet target');
    // 主窗 + 过登录闸（同源 /login 写 token 再导航，掉坑笔记口径）
    let mainT = null;
    for (let i = 0; i < 15 && !mainT; i++) { await sleep(1000); mainT = (await targets()).find((t) => t.type === 'page' && String(t.url).startsWith(SERVER)); }
    if (!assert('前置:主窗target', !!mainT)) return finish();
    const cdp = await connectCdp(mainT.webSocketDebuggerUrl);
    const ev = async (expr) => { const r = await cdp.send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true }); return r.result ? r.result.value : null; };
    for (let i = 0; i < 15; i++) { const h = await ev('location.href').catch(() => ''); if (String(h).startsWith(SERVER) && await ev('document.readyState').catch(() => '') === 'complete') break; await sleep(500); }
    if (!await ev("location.pathname").then(p => p === '/settings')) {
      await ev("localStorage.setItem('ll_token'," + JSON.stringify(token) + ")");
      await cdp.send('Page.navigate', { url: SERVER + '/settings' });
      for (let i = 0; i < 20; i++) { await sleep(700); const p = await ev("location.pathname").catch(() => ''); const st = await ev("document.readyState").catch(() => ''); if (p === '/settings' && st === 'complete') break; }
    }
    // T2 桥在位
    assert('T2 包体 llPetCtl 桥', await ev("typeof window.llPetCtl === 'object' && typeof window.llPetCtl.status === 'function'") === true);
    // T3 status 往返（设置页→pet:ctl→PetBridge 全链路）
    const st = await ev("llPetCtl.status().then(s => JSON.stringify(s))");
    let stj = null; try { stj = JSON.parse(st); } catch (e) {}
    assert('T3 status 往返 open=true', !!stj && stj.ok === true && stj.open === true, st);
    // T4 hide 销毁
    await ev("llPetCtl.hide()");
    await sleep(1200);
    const gone = !(await targets()).some((t) => String(t.url).startsWith('pet://'));
    const st2 = await ev("llPetCtl.status().then(s => JSON.stringify(s))");
    let st2j = null; try { st2j = JSON.parse(st2); } catch (e) {}
    assert('T4 hide 后窗销毁+state同步', gone && !!st2j && st2j.open === false, st2);
    // T5 手动唤出找回（force 语义）
    await ev("llPetCtl.show()");
    let back = false;
    for (let i = 0; i < 10 && !back; i++) { await sleep(600); back = (await targets()).some((t) => String(t.url).startsWith('pet://')); }
    assert('T5 hide 后设置页唤回(缺口修复)', back);
    // T6 包内 VRMA 链路：连宠物窗点「炫耀」→ clip 开播（验证随包 vrma 素材 + pet:// 白名单 + 插件解析）
    let t6 = 'no-pet-target';
    const petT2 = (await targets()).find((x) => String(x.url).startsWith('pet://local/pet.html'));
    if (petT2) {
      const pcdp = await connectCdp(petT2.webSocketDebuggerUrl);
      const pev = async (expr) => { const r = await pcdp.send('Runtime.evaluate', { expression: expr, returnByValue: true }); return r.result ? r.result.value : null; };
      t6 = String(await pev("JSON.stringify({err:(window.__petDebug||{}).clipErr,ready:(window.__petDebug||{}).ready})"));
      // hide→show 重建后模型加载需数秒，ready 前点按钮会被「形象还没加载好」拒（首轮 FAIL 根因）
      let rdy = false;
      for (let i = 0; i < 30; i++) {
        rdy = await pev("(window.__petDebug||{}).ready === true") === true;
        if (rdy) break;
        await sleep(500);
      }
      await pev("document.getElementById('btnPose').click()");
      let playing = '';
      for (let i = 0; i < 20; i++) {
        await sleep(500);
        playing = String(await pev("(window.__petDebug||{}).clip||''"));
        if (playing) break;
      }
      assert('T6 包内点炫耀→VRMA开播(素材+协议进包)', !!playing, 'clip=' + playing + ' ready=' + rdy + ' preload=' + t6);
      // T7 七轮修复进包实弹：自绘拖动桥在位 + 非课堂待机常活（用户实报：刚打开装死）
      const hasDrag = await pev("typeof window.llPet.dragMove === 'function'") === true;
      const seedA = await pev("(window.__petDebug||{}).moodSeed||0");
      await sleep(6000); // moodReseed 2.5~4s 一摇，6s 窗口内必增——不增即待机休眠
      const seedB = await pev("(window.__petDebug||{}).moodSeed||0");
      assert('T7 包内待机常活+拖动桥在位(七轮修复)', hasDrag && Number(seedB) > Number(seedA),
        'dragMove=' + hasDrag + ' seed=' + seedA + '->' + seedB);
      // T8 八轮修复实弹：resize 桥在位 + 待机自动表演（用户实报「一个姿势」）。
      // 先等当前 clip（T6 炫耀或已自行起播的自动表演）归空，再观察无人点播自行再起
      const hasRz = await pev("typeof window.llPet.resize === 'function'") === true;
      let emptied = false, autoClip = '';
      for (let i = 0; i < 20; i++) {
        await sleep(1500);
        const c = String(await pev("(window.__petDebug||{}).clip||''"));
        if (!c) { emptied = true; continue; }
        if (emptied) { autoClip = c; break; } // 归空后自行再起 = 自动表演
      }
      assert('T8 包内待机自动表演+resize桥在位(八轮修复)', hasRz && !!autoClip,
        'resize=' + hasRz + ' autoClip=' + autoClip);
      // T9 九轮实弹：登场挥手（用户实报「初始动作太人偶」）——形象装配完 intro 标志应为 1
      const intro9 = await pev("(window.__petDebug||{}).intro||0");
      const bg9 = await pev("getComputedStyle(document.body).backgroundColor");
      assert('T9 包内登场挥手+整窗真透明(九轮修复)', Number(intro9) === 1 && (bg9 === 'transparent' || bg9 === 'rgba(0, 0, 0, 0)'),
        'intro=' + intro9 + ' bg=' + bg9);
      // T10 十轮实弹（用户实报「Q 版特写只剩头发」）：头锚定取景在包内生效——
      // headH 实测非零，且 faceDist 与头高/FOV 数学自洽（证明包里跑的是新标尺而非旧身高公式）
      const d10 = await pev("[ (window.__petDebug||{}).headH||0, (window.__petDebug||{}).faceDist||0, (window.__petDebug||{}).fov||0 ].join('|')");
      const [hh10, fd10, fov10] = String(d10).split('|').map(Number);
      const exp10 = hh10 / (2 * 0.86 * Math.tan((fov10 * Math.PI / 180) / 2));
      assert('T10 包内特写头锚定生效(十轮修复)', hh10 > 0 && fd10 > 0 && Math.abs(fd10 - exp10) / exp10 < 0.02,
        'headH=' + hh10 + ' faceDist=' + fd10 + ' expect=' + Math.round(exp10 * 1000) / 1000);
      // T11 十一轮实弹（用户裁定「上课全程近镜头直到下课」）：真实引擎事件契约
      // sessionActive 注入 → lesson 置位且相机钉近；断开 → 拉回全身
      await pev("window.llPet.testInject({type:'state',state:{sessionActive:true}})");
      await sleep(1600);
      const l11 = await pev("[(window.__petDebug||{}).lesson===true,(window.__petDebug||{}).speaking===true||(window.__petDebug||{}).speaking===false,(window.__petDebug||{}).camDist||0,(window.__petDebug||{}).faceDist||0].join(',')");
      await pev("window.llPet.testInject({type:'tts',state:'sentence',text:'同学们看这里'})");
      await sleep(700);
      const sp11 = await pev("(window.__petDebug||{}).speaking===true");
      // 先 barge 清场（否则 6s 气泡定时器未走、speaking 仍 true 会掩盖「下课才拉回」判定）
      await pev("window.llPet.testInject({type:'barge'})");
      await sleep(400);
      await pev("window.llPet.testInject({type:'state',state:{sessionActive:false}})");
      await sleep(2600);
      const o11 = await pev("[(window.__petDebug||{}).lesson===false,(window.__petDebug||{}).camDist||0,(window.__petDebug||{}).faceDist||0].join(',')");
      const a11 = String(l11).split(','); const b11 = String(o11).split(',');
      assert('T11 包内上课近镜头+下课拉回(十一轮修复)', a11[0] === 'true' && sp11 === true && Number(a11[2]) < Number(a11[3]) * 1.6 && b11[0] === 'true' && Number(b11[1]) > Number(b11[2]) * 1.6,
        'on=' + l11 + ' off=' + o11 + ' sp=' + JSON.stringify(sp11));
      pcdp.ws.close();
    } else {
      assert('T6 包内点炫耀→VRMA开播(素材+协议进包)', false, t6);
      assert('T7 包内待机常活+拖动桥在位(七轮修复)', false, 'no pet target');
      assert('T8 包内待机自动表演+resize桥在位(八轮修复)', false, 'no pet target');
      assert('T9 包内登场挥手+整窗真透明(九轮修复)', false, 'no pet target');
      assert('T10 包内特写头锚定生效(十轮修复)', false, 'no pet target');
      assert('T11 包内上课近镜头+下课拉回(十一轮修复)', false, 'no pet target');
    }
    cdp.ws.close();
  } finally {
    child.kill();
    await sleep(800);
    try { fs.rmSync(USER_DATA, { recursive: true, force: true }); } catch (e) {}
  }
  finish();
})().catch((e) => { assert('异常', false, e.message); finish(); });
function finish() {
  fs.writeFileSync('e:\\LLM\\LectureLearnLoop\\_tmp_review\\_pkg_smoke_result.txt', results.join('\n'));
  const pass = results.filter((r) => r.startsWith('PASS')).length;
  console.log('SMOKE ' + pass + '/' + results.length + '\n' + results.join('\n'));
  setTimeout(() => process.exit(results.some((r) => r.startsWith('FAIL')) ? 1 : 0), 500);
}
