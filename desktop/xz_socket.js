/**
 * 小智语音通道 WS 客户端（电脑小智，2026-11-05）。
 *
 * 协议 1:1 移植自 APK 参考实现 XiaozhiSocket.java（协议照抄固件 websocket_protocol.cc）：
 *  - 连上先发 hello（声明 opus / 16000 / 单声道 / 60ms，不带 mcp features）
 *  - 服务端回 hello 带 session_id 和下行采样率（通常 24000，与上行不同）
 *  - 文本帧 = JSON 控制消息（stt/tts/llm/alert），二进制帧 = opus 音频
 *  - 二进制帧头按 Protocol-Version：v1 裸帧；v2 加 16 字节头；v3 加 4 字节头
 *  - 打断路径：abort（可带 reason=wake_word_detected）+ listen start/stop
 *
 * 设计约束：
 *  - 纯 Node（依赖 ws），主进程用；单测可注入 mock WebSocket，无需真网络。
 *  - stale 纪律（APK v1.9.24 教训）：实例 close 后被新 connect 替换，
 *    路上迟到的回调一律丢弃，否则旧 socket 的事件会污染新连接状态机。
 */
'use strict';

const UP_RATE = 16000;
const FRAME_MS = 60;

class XzSocket {
  /**
   * @param {object} opts
   *   url / token / version(1|2|3) / deviceId / clientId — 连接配置
   *   listener — { onOpen, onReady(sessionId, sampleRate, frameDuration),
   *                onStt(text), onTtsStart, onTtsSentence(text), onTtsStop,
   *                onEmotion(emotion), onAudio(opusBuffer),
   *                onClose(reason), onError(msg) }
   *   WebSocketImpl — 可选，默认 require('ws')（测试注入 mock 用）
   *   now — 可选时钟（测试注入）
   */
  constructor(opts) {
    this.listener = opts.listener;
    this.url = opts.url;
    this.token = opts.token || '';
    this.version = opts.version >= 1 && opts.version <= 3 ? Math.floor(opts.version) : 1;
    this.deviceId = opts.deviceId || '';
    this.clientId = opts.clientId || '';
    this._WS = opts.WebSocketImpl || require('ws');
    this._now = opts.now || (Date.now ? Date.now : (() => 0));
    this.ws = null;
    this.sessionId = '';
    this.ready = false;
    this.userClosed = false;
    this.stale = false;       // 已被 close（被新实例替换）：迟到回调全丢
    this._pingTimer = null;
    this._notified = false;   // onClose 幂等：error+close 双事只上报一次（防重连链并行）
    this._aliveMs = 0;        // 最近一次收到 message/pong 的时刻：半开/静默失联探测
  }

  isReady() { return this.ready && this.ws != null; }

  connect() {
    if (!this.url) { this._err('还没有服务器地址，请先完成小智设备注册'); return; }
    this.userClosed = false;
    const headers = {
      'Protocol-Version': String(this.version),
      'Device-Id': this.deviceId,
      'Client-Id': this.clientId,
    };
    if (this.token) {
      headers.Authorization = this.token.includes(' ') ? this.token : 'Bearer ' + this.token;
    }
    let ws;
    try {
      ws = new this._WS(this.url, { headers, perMessageDeflate: false });
    } catch (e) {
      this._err('建连失败：' + e.message);
      return;
    }
    this.ws = ws;
    ws.on('open', () => {
      if (this.stale) return;
      this._aliveMs = this._now();
      this._safe('onOpen');
      this._sendHello();
      // okhttp pingInterval(20s) 等价：定时 ping + 存活看门狗——两个周期以上没收到
      // 任何 message/pong 判半开失联，主动 close 走重连（光 ping 不判 pong 探不到静默断）
      this._pingTimer = setInterval(() => {
        if (this.stale || !this.ws) return;
        if (this._now() - this._aliveMs > 45000) { try { this.ws.close(); } catch (e) { /* 已死 */ } return; }
        try { this.ws.ping(); } catch (e) { /* close 竞态，忽略 */ }
      }, 20000);
      if (this._pingTimer.unref) this._pingTimer.unref();
    });
    if (ws.on) ws.on('pong', () => { this._aliveMs = this._now(); });
    ws.on('message', (data, isBinary) => {
      if (this.stale) return;
      this._aliveMs = this._now();
      if (isBinary) this._handleBinary(data);
      else {
        let text;
        try { text = Buffer.isBuffer(data) ? data.toString('utf8') : String(data); }
        catch (e) { return; }
        this._handleText(text);
      }
    });
    ws.on('close', (code, reason) => {
      this.ready = false;
      this._clearPing();
      if (this.stale || this._notified) return;
      this._notified = true;
      // 把关闭码带上（1000=云端正常关），排查断线要用（APK v1.9.17 教训）
      this._safe('onClose', code + ':' + (reason && reason.toString ? reason.toString() : ''));
    });
    ws.on('error', (e) => {
      if (this.stale) return;
      this.ready = false;
      if (!this.userClosed) {
        this._safe('onError', '连接异常：' + (e && e.message ? e.message : String(e)));
        // 握手失败靠 close 事件解锁上层重连（APK v1.9.24）；不再手动补 onClose——
        // node ws error 后必发 close，双报会让 _maybeReconnect 被调两次开出并行重连链
        if (this.ws) { try { this.ws.close(); } catch (err) { /* 已死 */ } }
        // 兼容 close 不来的实现：3s 安全阀仍补报一次（_notified 保证全局只报一次）
        const guard = setTimeout(() => {
          if (!this.stale && !this._notified) {
            this._notified = true;
            this._safe('onClose', 'failure');
          }
        }, 3000);
        if (guard.unref) guard.unref();
      }
    });
  }

  _clearPing() {
    if (this._pingTimer) { clearInterval(this._pingTimer); this._pingTimer = null; }
  }

  _safe(name, ...args) {
    const f = this.listener && this.listener[name];
    if (typeof f === 'function') { try { f(...args); } catch (e) { /* 回调异常不断链 */ } }
  }

  _err(msg) { this._safe('onError', msg); }

  _sendHello() {
    try {
      const o = {
        type: 'hello',
        version: this.version,
        // 不带 mcp：免得服务端把工具调用发到设备侧（工具走我方 MCP 桥）
        features: {},
        transport: 'websocket',
        audio_params: { format: 'opus', sample_rate: UP_RATE, channels: 1, frame_duration: FRAME_MS },
      };
      this._sendText(JSON.stringify(o));
    } catch (e) {
      this._err('hello 发送失败：' + e.message);
    }
  }

  _handleText(text) {
    let o;
    try { o = JSON.parse(text); } catch (e) { return; }
    const type = String(o.type || '');
    switch (type) {
      case 'hello': {
        this.sessionId = String(o.session_id || '');
        let rate = 24000, frame = FRAME_MS;
        const ap = o.audio_params;
        if (ap && typeof ap === 'object') {
          rate = Number(ap.sample_rate) || 24000;
          frame = Number(ap.frame_duration) || FRAME_MS;
        }
        this.ready = true;
        this._safe('onReady', this.sessionId, rate, frame);
        break;
      }
      case 'stt': this._safe('onStt', String(o.text || '')); break;
      case 'tts': {
        const state = String(o.state || '');
        if (state === 'start') this._safe('onTtsStart');
        else if (state === 'stop') this._safe('onTtsStop');
        else if (state === 'sentence_start') this._safe('onTtsSentence', String(o.text || ''));
        break;
      }
      case 'llm': this._safe('onEmotion', String(o.emotion || '')); break;
      case 'alert':
        // 服务端弹的提示，当字幕用
        this._safe('onTtsSentence', String(o.message || ''));
        break;
      default:
        // mcp / system / 其他：设备侧不处理（APK 同）
        break;
    }
  }

  /** 二进制帧按 version 去头 → 纯 opus payload */
  _handleBinary(buf) {
    const data = Buffer.isBuffer(buf) ? buf : Buffer.from(buf);
    let payload;
    if (this.version === 2) {
      if (data.length < 16) return;
      const size = data.readUInt32BE(12);
      if (size <= 0 || 16 + size > data.length) return;
      payload = data.subarray(16, 16 + size);
    } else if (this.version === 3) {
      if (data.length < 4) return;
      const size = ((data[2] & 0xFF) << 8) | (data[3] & 0xFF);
      if (size <= 0 || 4 + size > data.length) return;
      payload = data.subarray(4, 4 + size);
    } else {
      payload = data;
    }
    this._safe('onAudio', Buffer.from(payload)); // copy：subarray 视图随底层 buffer 生命周期漂移
  }

  _sendText(text) {
    if (this.ws) { try { this.ws.send(text); } catch (e) { /* 断链竞态 */ } }
  }

  _sendJson(json) {
    if (!this.ws) { this._err('消息发送失败：未连接'); return; }
    try { this.ws.send(json); } catch (e) { this._err('消息发送失败：' + e.message); }
  }

  _sidJson(extra) {
    return JSON.stringify(Object.assign({ session_id: this.sessionId }, extra));
  }

  listenStart(mode) {
    this._sendJson(this._sidJson({ type: 'listen', state: 'start', mode: mode || 'auto' }));
  }
  listenStop() {
    this._sendJson(this._sidJson({ type: 'listen', state: 'stop' }));
  }
  listenDetect(wakeWord) {
    this._sendJson(this._sidJson({ type: 'listen', state: 'detect', text: String(wakeWord || '') }));
  }
  abort() {
    this._sendJson(this._sidJson({ type: 'abort' }));
  }
  abortWakeWord() {
    this._sendJson(this._sidJson({ type: 'abort', reason: 'wake_word_detected' }));
  }

  /** 上行 opus 包：按 version 加帧头（v1 裸帧）。返回是否发出 */
  sendAudio(opus) {
    if (!this.ws || !this.ready) return false;
    let frame;
    if (this.version === 2) {
      frame = Buffer.alloc(16 + opus.length);
      frame[1] = 2;
      frame.writeUInt32BE(this._now() >>> 0, 8);          // 时间戳低 32 位
      frame.writeUInt32BE(opus.length, 12);               // payload 长度
      opus.copy(frame, 16);
    } else if (this.version === 3) {
      frame = Buffer.alloc(4 + opus.length);
      frame.writeUInt16BE(opus.length, 2);
      opus.copy(frame, 4);
    } else {
      frame = opus;
    }
    try { this.ws.send(frame); return true; } catch (e) { return false; }
  }

  /** 主动关闭：置 stale（迟到回调全丢）+ userClosed（不触发重连语义） */
  close() {
    this.userClosed = true;
    this.stale = true;
    this.ready = false;
    this._clearPing();
    const w = this.ws;
    this.ws = null;
    if (w) { try { w.close(1000, 'bye'); } catch (e) { /* 已死 */ } }
  }
}

module.exports = { XzSocket, UP_RATE, FRAME_MS };
