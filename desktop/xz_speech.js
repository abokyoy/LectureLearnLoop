/**
 * 课堂字幕上报（v0.2.2 两段式黑板）。
 *
 * 职责：把语音引擎事件里的「老师口播逐句 / 学生识别句」送到服务端 /api/board/speech，
 * 让黑板上半区能滚动字幕、图被顶走时能把老师针对它说的话烧进 PNG。
 *
 * 纪律：
 * - 任何失败一律静默（未上课/离线/服务端拒收都不许影响课堂，也不许抛进事件循环）；
 * - 上报走注入的 request（main.js 的 serverRequest），本模块不碰 token/fetch，方便单测；
 * - 入口先洗控制字符 + 截 200 字（与服务端 append_speech 同口径，双闸）。
 */
'use strict';

const TEXT_MAX = 200;

function createSpeechReporter(deps) {
  deps = deps || {};
  const request = deps.request;
  const now = deps.now || (() => Date.now());
  if (typeof request !== 'function') throw new Error('createSpeechReporter 需要 request(method, path, body)');

  function clean(s) {
    return String(s == null ? '' : s).replace(/[\u0000-\u001f\u007f]+/g, ' ').trim();
  }

  /** 上报一句；返回 Promise（永不 reject），空句返回 null */
  function report(role, text) {
    const t = clean(text);
    if (!t) return null;
    const body = { role: role, text: t.slice(0, TEXT_MAX), ts: now() };
    let p;
    try {
      p = Promise.resolve(request('POST', '/api/board/speech', body));
    } catch (e) {
      return Promise.resolve(null);
    }
    return p.then(() => body, () => null);   // 失败静默：丢一句不丢课堂
  }

  /** 事件入口：tts 逐句 = teacher，stt = student；其它事件忽略 */
  function onEvent(evt) {
    if (!evt || typeof evt !== 'object') return null;
    if (evt.type === 'stt') return report('student', evt.text);
    if (evt.type === 'tts' && evt.state === 'sentence') return report('teacher', evt.text);
    return null;
  }

  return { report, onEvent, clean, TEXT_MAX };
}

module.exports = { createSpeechReporter };
