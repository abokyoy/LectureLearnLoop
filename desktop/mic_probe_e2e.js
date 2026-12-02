/**
 * mic_probe_e2e.js —— 麦克风探测 v0.2.4 实页端到端自证（需先带 fake 媒体设备启动 exe + 9223 CDP）
 * 步骤：开语音窗 → 打开探测面板 → 并行检测 → 读排名 → 采用 → 校验记忆
 *       → 模拟重启（reload）校验按名字恢复 → startMic exact 硬锁定可用
 * 结果落盘 _mic_probe_e2e_result.txt，截图 _mic_probe_rank.png。
 */
'use strict';
const http = require('http');
const fs = require('fs');
const path = require('path');
const WebSocket = require('ws');

const OUT = path.join(__dirname, '_mic_probe_e2e_result.txt');
const SHOT = path.join(__dirname, '_mic_probe_rank.png');
const lines = [];
function log(s) { lines.push(s); console.log(s); fs.writeFileSync(OUT, lines.join('\n')); }
function getJSON(url) {
  return new Promise((res, rej) => http.get(url, (r) => {
    let d = ''; r.on('data', (c) => (d += c)); r.on('end', () => { try { res(JSON.parse(d)); } catch (e) { rej(e); } });
  }).on('error', rej));
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// target 出现 ≠ 页面脚本执行完：轮询到指定全局函数就位才能开测
async function waitFn(page, name, timeoutMs = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const v = await page.ev(`return typeof ${name};`);
      if (v === 'function') return;
    } catch (e) { /* 页面还在加载 */ }
    await sleep(500);
  }
  throw new Error('page function not ready: ' + name);
}

async function attach(matchFn) {
  for (let i = 0; i < 40; i++) {
    try {
      const ts = await getJSON('http://127.0.0.1:9223/json');
      const t = ts.find(matchFn);
      if (t) {
        const ws = new WebSocket(t.webSocketDebuggerUrl, { perMessageDeflate: false });
        await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
        let id = 0;
        const send = (method, params) => new Promise((res, rej) => {
          const mid = ++id;
          const to = setTimeout(() => rej(new Error(method + ' timeout')), 30000);
          const onMsg = (raw) => {
            const m = JSON.parse(raw);
            if (m.id === mid) { ws.off('message', onMsg); clearTimeout(to); m.error ? rej(new Error(JSON.stringify(m.error))) : res(m.result); }
          };
          ws.on('message', onMsg);
          ws.send(JSON.stringify({ id: mid, method, params: params || {} }));
        });
        const ev = async (expr) => {
          const r = await send('Runtime.evaluate', { expression: '(async()=>{' + expr + '})()', awaitPromise: true, returnByValue: true });
          if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails.exception && r.exceptionDetails.exception.description || r.exceptionDetails.text).slice(0, 300));
          return r.result.value;
        };
        return { ws, send, ev, url: t.url };
      }
    } catch (e) { /* exe 未起完 */ }
    await sleep(1500);
  }
  throw new Error('target not found: ' + matchFn);
}

(async () => {
  let pass = 0, fail = 0;
  const ok = (cond, name) => { if (cond) { pass++; log('PASS ' + name); } else { fail++; log('FAIL ' + name); } };
  fs.writeFileSync(OUT, 'RUNNING\n'); lines.length = 0;

  // 1) 主窗（9992 页面）→ 弹语音窗
  const main = await attach((t) => t.type === 'page' && /9992|oicp/.test(t.url) && !/xiaozhi_voice|overlay|capture/.test(t.url));
  await main.ev('await window.xzVoice.openPanel(); return true;');
  main.ws.close();

  // 2) 语音窗：等脚本就绪 → 开面板 → 检测
  const v = await attach((t) => t.type === 'page' && /xiaozhi_voice/.test(t.url));
  log('voice page: ' + v.url);
  await waitFn(v, 'openProbe');
  await v.ev('openProbe(); return true;');
  const phaseAfterRun = await v.ev('await runProbe(); return probe.phase;');
  ok(phaseAfterRun === 'noise' || phaseAfterRun === 'speech', 'E1 probe started, phase=' + phaseAfterRun);

  // 3) 等检测完成（1.2s 底噪 + 4.5s 说话 + 收尾）
  await sleep(7500);
  const rank = await v.ev('return JSON.stringify({phase:probe.phase, running:probe.running, pick:probe.pickIdx, results:probe.results.map(r=>({label:r.label,score:r.score,level:r.level,reason:r.reason}))});');
  const R = JSON.parse(rank);
  log('E2 rank json: ' + rank);
  ok(R.phase === 'idle' && !R.running, 'E2a probe finished and streams cleaned');
  ok(R.results.length >= 1, 'E2b at least one device probed');
  const scored = R.results.filter((r) => r.score > 0);
  ok(scored.length >= 1, 'E2c fake device produced positive score');
  ok(R.pick >= 0, 'E2d best result pre-picked');
  ok(R.results.every((r, i) => i === 0 || R.results[i - 1].score >= r.score), 'E2e results ranked descending');

  // 4) 排名截图（识图核对版式）
  const shot = await v.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
  log('SHOT saved: ' + SHOT);

  // 5) 采用 → 记忆落盘
  const pref = await v.ev('adoptProbe(); return JSON.stringify(loadMicPref());');
  log('E5 pref: ' + pref);
  const p = JSON.parse(pref);
  ok(p && p.label && p.label === R.results[R.pick].label, 'E5a adopted label matches picked result');

  // 6) 模拟重启：reload 后按名字恢复下拉选择
  await v.send('Page.reload', {});
  await waitFn(v, 'listDevices');
  const restored = await v.ev(`
    await listDevices();
    const o = $('selDev').selectedOptions[0];
    return JSON.stringify({ selLabel: o ? o.textContent : null, selId: $('selDev').value, pref: loadMicPref() });
  `);
  const rs = JSON.parse(restored);
  log('E6 restored: ' + restored);
  ok(rs.selLabel === rs.pref.label, 'E6a dropdown auto-restored to remembered device by label');

  // 7) exact 硬锁定起麦可用（fake 设备同一 deviceId）
  const micOk = await v.ev('return await startMic();');
  ok(micOk === true, 'E7 exact-locked startMic works with remembered device');
  await v.ev('stopMic(); return true;');

  // 8) 评审回归：双击互斥（M1）+ 探测中途 closeProbe 取消（M2），收尾必须不留幽灵
  await v.ev('openProbe(); runProbe(); runProbe(); return true;'); // 模拟快速双击
  await sleep(1500); // 无论停在开通道循环还是已进 setInterval，都该被 epoch 作废
  await v.ev('closeProbe(); return true;');
  await sleep(1500);
  const ghost = await v.ev('return JSON.stringify({running:probe.running, starting:probe.starting, chans:probe.chans.length, timer:!!probe.timer, phase:probe.phase, results:probe.results.length});');
  const G = JSON.parse(ghost);
  ok(!G.running && !G.starting && G.chans === 0 && !G.timer && G.phase === 'idle', 'E8 double-click + mid-run closeProbe aborted cleanly, no ghost probe: ' + ghost);

  // 9) 候选列表已滤掉 default/communications 别名（评审 M5）：采到的 deviceId 必须是真实硬件 id
  // 注意 runProbe 的 await 只覆盖开通道阶段，排名由定时器异步产出，需等完整时长后再读
  await v.ev(`
    const devs = await navigator.mediaDevices.enumerateDevices();
    const all = devs.filter(d => d.kind === 'audioinput');
    window.__real = all.filter(d => d.deviceId !== 'default' && d.deviceId !== 'communications').length;
    window.__alias = all.length - window.__real;
    openProbe(); runProbe(); return true;
  `);
  await sleep(7000);
  const aliasHit = await v.ev('return JSON.stringify({aliases: window.__alias, real: window.__real, probed: probe.results.map(r => r.deviceId)});');
  const A = JSON.parse(aliasHit);
  ok(A.probed.every((id) => id !== 'default' && id !== 'communications'), 'E9a probed candidates exclude alias deviceId');
  ok(A.probed.length === A.real, 'E9b probed count equals non-alias device count: ' + aliasHit);
  await v.ev('closeProbe(); return true;');
  v.ws.close();

  log('RESULT ' + pass + '/' + (pass + fail) + (fail ? ' FAIL=' + fail : ' ALL PASS'));
  process.exit(fail ? 1 : 0);
})().catch((e) => { log('ERR ' + (e && e.message || e)); process.exit(2); });
