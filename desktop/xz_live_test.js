/**
 * 电脑小智 · E5 真云实弹（node desktop/xz_live_test.js）。
 * 全程无需用户开口：真 OTA 注册（未绑定则打印 6 位激活码并轮询等待用户在
 * xiaozhi.me 控制台输入一次）→ 真 WS 连接 → 预录 16k wav（SAPI 合成问句）
 * 按 60ms 帧实时推上行 → 断言 stt 回显 / tts 下行音频帧 → 喂高声帧验证打断
 * （abort 被云端接受、连接不断）→ 下课。结果落盘 desktop/_live_result.txt。
 * 外网自适应：先直连 api.tenclass.net，失败且本机 10808 代理在听则走 CONNECT 隧道。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const net = require('net');
const tls = require('tls');
const http = require('http');
const https = require('https');
const { URL } = require('url');
const WS = require('ws');
const { XzVoiceEngine } = require('./xz_voice');

const OUT = [];
const DATA_DIR = path.join(__dirname, '_livedata');
const RESULT = path.join(__dirname, '_live_result.txt');
const WAV = process.argv[2] || path.join(__dirname, '_live_query.wav');
let failed = false;
function log(s) { OUT.push(s); console.log(s); try { fs.writeFileSync(RESULT, OUT.join('\n'), 'utf8'); } catch (e) {} }
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function ok(name, cond, extra) {
  if (cond) log('PASS ' + name + (extra ? ' [' + extra + ']' : ''));
  else { failed = true; log('FAIL ' + name + (extra ? ' [' + extra + ']' : '')); }
}

/* ---------------- 代理自适应 ---------------- */
function tcpProbe(host, port, ms) {
  return new Promise((resolve) => {
    const s = net.connect({ host, port });
    const t = setTimeout(() => { s.destroy(); resolve(false); }, ms || 1000);
    s.on('connect', () => { clearTimeout(t); s.destroy(); resolve(true); });
    s.on('error', () => { clearTimeout(t); resolve(false); });
  });
}
class TunnelAgent extends https.Agent {
  constructor(p) { super(); this.p = p; }
  createConnection(opts, cb) {
    const req = http.request({
      host: this.p.host, port: this.p.port, method: 'CONNECT',
      path: opts.hostname + ':' + (opts.port || 443), agent: false,
    });
    req.end();
    req.on('connect', (res, sock) => {
      if (res.statusCode !== 200) { try { sock.destroy(); } catch (e) {} cb(new Error('CONNECT ' + res.statusCode)); return; }
      cb(null, tls.connect({ socket: sock, servername: opts.hostname }));
    });
    req.on('error', cb);
  }
}
let PROXY = null; // {host,port} 探测后置入
async function ensureProxyMode(targetUrl) {
  // 直连探测：对 OTA 域做一次 HEAD（1.5s 超时）；不通且 10808 在听 → 走隧道
  const direct = await new Promise((resolve) => {
    const req = https.request(targetUrl, { method: 'HEAD', agent: false, timeout: 1500 }, (res) => { res.destroy(); resolve(true); });
    req.on('error', () => resolve(false));
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.end();
  });
  if (direct) { log('NET direct ok'); return; }
  if (await tcpProbe('127.0.0.1', 10808)) { PROXY = { host: '127.0.0.1', port: 10808 }; log('NET via local proxy 10808 (V2RAYN)'); return; }
  log('NET direct failed AND 10808 closed —— 后续请求仍按直连尝试');
}
function httpPost(url, body, headers) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const req = https.request({
      method: 'POST', hostname: u.hostname, port: u.port || 443, path: u.pathname + u.search,
      headers: Object.assign({ 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) }, headers),
      agent: PROXY ? new TunnelAgent(PROXY) : false,
      timeout: 15000,
    }, (res) => {
      let text = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { text += c; });
      res.on('end', () => resolve({ status: res.statusCode, text }));
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(new Error('ota timeout')); });
    req.write(body);
    req.end();
  });
}
function WebSocketImpl(url, opts) {
  const o = Object.assign({}, opts);
  if (PROXY) o.agent = new TunnelAgent(PROXY);
  return new WS(url, o);
}

/* ---------------- wav 读取（16k mono pcm16） ---------------- */
function readWav16k(file) {
  const buf = fs.readFileSync(file);
  assert.strictEqual(buf.toString('ascii', 0, 4), 'RIFF', 'not RIFF');
  let off = 12, fmt = null, data = null;
  while (off + 8 <= buf.length) {
    const id = buf.toString('ascii', off, off + 4);
    const sz = buf.readUInt32LE(off + 4);
    if (id === 'fmt ') fmt = { codec: buf.readUInt16LE(off + 8), channels: buf.readUInt16LE(off + 10), rate: buf.readUInt32LE(off + 12), bits: buf.readUInt16LE(off + 22) };
    else if (id === 'data') data = buf.subarray(off + 8, off + 8 + sz);
    off += 8 + sz + (sz % 2);
  }
  assert.ok(fmt && fmt.codec === 1 && fmt.bits === 16, 'need pcm16 wav');
  let i16 = new Int16Array(data.buffer, data.byteOffset, Math.floor(data.length / 2));
  if (fmt.channels === 2) {                    // 兜底：双声道取均值
    const m = new Int16Array(i16.length / 2);
    for (let i = 0; i < m.length; i++) m[i] = Math.round((i16[2 * i] + i16[2 * i + 1]) / 2);
    i16 = m;
  }
  if (fmt.rate !== 16000) {                    // 兜底：整数倍降采样（线性）
    const step = fmt.rate / 16000;
    const m = new Int16Array(Math.floor(i16.length / step));
    for (let i = 0; i < m.length; i++) m[i] = i16[Math.floor(i * step)];
    i16 = m;
  }
  return i16;
}

/* ---------------- 主流程 ---------------- */
(async () => {
  try {
    if (!fs.existsSync(DATA_DIR)) fs.mkdirSync(DATA_DIR, { recursive: true });
    await ensureProxyMode('https://api.tenclass.net/xiaozhi/ota/');

    const events = [];
    const panel = { play: 0, playBytes: 0, holds: 0, flushes: 0, resumes: 0 };
    const engine = new XzVoiceEngine({
      configDir: DATA_DIR,
      httpPost,
      WebSocketImpl,
      now: () => Date.now(),
      windowOps: {
        send: (ch, p) => {
          if (ch === 'play') { panel.play++; panel.playBytes += p.pcm.length; }
          if (ch === 'hold') panel.holds++;
          if (ch === 'flush') panel.flushes++;
          if (ch === 'resume') panel.resumes++;
        },
      },
      onEvent: (e) => events.push(e),
    });

    // 1) 注册/绑定
    let st = engine.getState();
    if (!st.registered) {
      const r = await engine.register();
      st = engine.getState();
      if (!r.bound) log('ACTIVATION_REQUIRED code=' + r.code + ' （请在 xiaozhi.me 控制台→设备 输入后等待轮询）');
    }
    // 未绑定则轮询等待用户输码（最多 8 分钟；已绑定直接过）
    let bound = engine.getState().bound;
    for (let i = 0; i < 32 && !bound; i++) {
      await sleep(15000);
      try { const r = await engine.register(); bound = r.bound; } catch (e) { log('register retry err: ' + e.message); }
      if (bound) break;
    }
    ok('L1 device bound (activated)', bound);
    if (!bound) throw new Error('awaiting activation timeout —— 用户在控制台输码后重跑本脚本即可');

    // 2) 上课 + hello ready
    await engine.lessonStart();
    let ready = false;
    for (let i = 0; i < 100 && !ready; i++) { await sleep(100); ready = events.some((e) => e.type === 'ready'); }
    ok('L2 ws hello ready', ready, 'downRate=' + engine.getState().downRate);

    // 3) 推预录问句（实时 60ms/帧）+ 尾随静音让服务端 VAD 判停
    const pcm = readWav16k(WAV);
    log('WAV ' + WAV + ' samples=' + pcm.length + ' dur=' + (pcm.length / 16).toFixed(1) + 's');
    const frame = (i) => pcm.subarray(i * 960, Math.min(pcm.length, (i + 1) * 960));
    const nF = Math.ceil(pcm.length / 960);
    const pushFrame = async (f) => {
      const b = Buffer.alloc(960 * 2);
      for (let i = 0; i < 960; i++) b.writeInt16LE(f[i] || 0, i * 2);
      engine.handleMicFrame(b);
      await sleep(60);
    };
    for (let i = 0; i < nF; i++) await pushFrame(frame(i));
    for (let i = 0; i < 40; i++) await pushFrame(new Int16Array(960)); // 2.4s 静音尾巴

    // 4) 断言 stt 回显
    let sttEv = null;
    for (let i = 0; i < 100 && !sttEv; i++) { await sleep(100); sttEv = events.find((e) => e.type === 'stt'); }
    ok('L3 cloud stt echo', !!sttEv, sttEv ? sttEv.text : 'none');

    // 5) 断言 tts 下行（sentence + 音频帧解码送播）
    let ttsEv = null;
    for (let i = 0; i < 300 && !ttsEv; i++) { await sleep(100); ttsEv = events.find((e) => e.type === 'tts' && e.state === 'sentence'); }
    ok('L4 cloud tts sentence', !!ttsEv, ttsEv ? ttsEv.text : 'none');
    // 5) 等下行音频真解码落地（云端快于实时；收到 >2s 音频即断言，随即抢本地排空窗口打断）
    for (let i = 0; i < 100 && panel.playBytes < 2 * 24000; i++) await sleep(50);
    ok('L5 downlink opus decoded to play', panel.playBytes > 2 * 24000, 'frames=' + panel.play + ' bytes=' + panel.playBytes);

    // 6) 打断：本地还在放音（pendingStopAt 未到）立刻猛喂高声帧 → BargeGate hold→abort，
    //    云端接受（连接不断、在途被丢）；不能固定睡 3s——会把排空窗口睡过去（本轮实锤）
    const loud = new Int16Array(960);
    for (let i = 0; i < 960; i++) loud[i] = Math.round(9000 * Math.sin(2 * Math.PI * 300 * i / 16000));
    const playBefore = panel.play;
    for (let k = 0; k < 30; k++) await pushFrame(loud);
    const bargeEv = events.find((e) => e.type === 'barge');
    ok('L6 barge-in accepted by cloud', !!bargeEv && engine.getState().sessionActive === true, 'barge=' + !!bargeEv + ' holds=' + panel.holds);
    // 7) 在途丢弃窗：abort 后立刻改喂静音（继续灌高声合成音会被云端 ASR 当成用户又开口，
    //    触发新一轮对话污染窗口——实锤假 FAIL 根因 stt=2/tts=5）。
    //    只统计「abort → 新一轮 tts start/sentence 出现前」的新增播放：
    //    旧段 tts stop 是合法收尾，新轮开播是业务正确，都不算在途泄漏
    const evBase = events.length;
    const quiet = new Int16Array(960);
    let newTurn = false;
    for (let i = 0; i < 50 && !newTurn; i++) {
      await pushFrame(quiet);
      newTurn = events.slice(evBase).some((e) => e.type === 'tts' && (e.state === 'start' || e.state === 'sentence'));
    }
    ok('L7 inflight tts dropped after abort', panel.play - playBefore <= 2, 'new plays=' + (panel.play - playBefore) + ' window=' + (newTurn ? 'until-new-turn' : '3s-quiet'));

    // 7) 下课收尾
    await engine.lessonStop();
    ok('L8 lesson stop clean', engine.getState().sessionActive === false);
    log('STATS events=' + JSON.stringify(events.reduce((m, e) => { m[e.type] = (m[e.type] || 0) + 1; return m; }, {})) +
        ' panel=' + JSON.stringify(panel));
  } catch (e) {
    failed = true;
    log('THREW ' + (e && e.stack ? e.stack : String(e)));
  }
  log('RESULT ' + (failed ? 'FAILED' : 'ALL PASS'));
  fs.writeFileSync(RESULT, OUT.join('\n'), 'utf8');
  process.exit(failed ? 1 : 0);
})();
