/**
 * 电脑小智 DSP 层（主进程 Node，纯计算无 IO，可被 node 断言直接测试）。
 *
 * 一、回声剥离：1:1 移植 APK TtsCanceller.java（v1.9.106 能量包络对齐 + 谱减掩蔽）：
 *   alignedDelayMs(mic, micRate, ref, refRate)  找录音里 TTS 回声的最优延迟；
 *   subtract(mic, ref, refRate, d, beta)        按帧掩蔽减掉 TTS 能量，返回干净 PCM。
 *   思路：我们就是播放方——小智每一点声音的原始数字信号都从本机过（ttsRing），
 *   与其相关度太低（<0.35）就原样使用，绝不出现"相减变相叠"的负效果。
 *
 * 二、打断（barge-in）「先停后判」状态机：移植 APK VoiceSession v1.9.53~113 语义：
 *   它说话期间哨兵检测到人声 → 【立即暂停出声】（hold），不等任何判定；
 *   hold 期间累计够 400ms 人声（换气 300ms hangover 内不清零）→ 确认打断：
 *   emit abort，丢弃在途 TTS 帧 1s（abort 不是瞬时的）；
 *   hold 期一直没人声 → 恢复播放（resume），resume 后 1.2s 基线不许学习；
 *   退下（exit）后静音闸 muted：云端收尾句到了也不能播。
 *   能量线 = 噪声基线 EMA * 3，钳在 [floor, cap]（远场/近场可配）。
 *
 * 数据约定：PCM 一律 Int16 单声道（TypedArray），时间是调用方注入的毫秒（可测试）。
 */
'use strict';

/* ==================== 一、回声剥离（TtsCanceller 移植） ==================== */

const FRAME_MS = 20;

/** 帧能量包络（RMS，数值单位毫化防浮点误差扩散） */
function envelope(sig, frameLen) {
  const n = Math.floor(sig.length / frameLen);
  const e = new Float64Array(n);
  for (let i = 0; i < n; i++) {
    let sum = 0;
    const base = i * frameLen;
    for (let j = 0; j < frameLen; j++) {
      const v = sig[base + j];
      sum += v * v;
    }
    e[i] = Math.min(1e6, Math.sqrt(sum / frameLen) * 1000);
  }
  return e;
}

/** 线性插值重采样（PCM16 单声道） */
function resample(inArr, fromRate, toRate, outLen) {
  if (fromRate === toRate) {
    const o = new Int16Array(Math.max(outLen, inArr.length));
    o.set(inArr);
    return o;
  }
  const n = inArr.length;
  const len = Math.max(1, outLen);
  const o = new Int16Array(len);
  const step = fromRate / toRate;
  for (let i = 0; i < len; i++) {
    const pos = i * step;
    let idx = Math.floor(pos);
    if (idx >= n - 1) idx = Math.max(0, n - 2);
    const frac = (idx + 1 < n) ? pos - idx : 0;
    const a = inArr[idx];
    const b = (idx + 1 < n) ? inArr[idx + 1] : a;
    o[i] = Math.round(a + (b - a) * frac);
  }
  return o;
}

function corr(a, ao, b, bo, len) {
  let sa = 0, sb = 0, saa = 0, sbb = 0, sab = 0;
  for (let i = 0; i < len; i++) {
    const x = a[ao + i], y = b[bo + i];
    sa += x; sb += y;
    saa += x * x; sbb += y * y;
    sab += x * y;
  }
  const va = saa - sa * sa / len, vb = sbb - sb * sb / len;
  if (va <= 0 || vb <= 0) return 0;
  return (sab - sa * sb / len) / Math.sqrt(va * vb);
}

/**
 * 在 [0, maxDelayMs] 里搜延迟 d，使"录音包络"与"参考包络右移 d 帧"最相关。
 * 参考取 mic 尾部对齐的等长窗口（ttsRing 里最近的内容就是正在播的）。
 * 返回最优延迟毫秒；相关性太低（<0.35）返回 -1 = 没找到可减的回声。
 */
function alignedDelayMs(mic, micRate, ref, refRate, maxDelayMs) {
  const mf = Math.max(1, Math.floor(micRate / 50));      // 20ms 帧样本数
  const rf = Math.max(1, Math.floor(refRate / 50));
  const em = envelope(mic, mf);
  if (em.length < 10) return -1;
  const refR = resample(ref, refRate, micRate, em.length * mf);
  const er0 = envelope(refR, mf);
  if (er0.length < 6) return -1;
  const maxD = Math.min(Math.floor((maxDelayMs || 200) / FRAME_MS), er0.length - 6);
  let bestD = -1;
  let bestC = 0.35;                                      // 相关性下限：太低认为无可减回声
  for (let d = 0; d <= maxD; d++) {
    // 回声 = 参考的【延迟】版：mic 帧 (d+i) 装的是 ref 帧 i 的内容 →
    // 配对 em[d+i] ↔ er0[i]（方向错则什么都对不上）
    const len = Math.min(em.length - d, er0.length);
    if (len < 6) break;
    const c = corr(em, d, er0, 0, len);
    if (c > bestC) { bestC = c; bestD = d; }
  }
  return bestD < 0 ? -1 : bestD * FRAME_MS;
}

/**
 * 谱减式掩蔽（帧级）：ref 按 d 对齐后每帧算抑制系数
 *   g = clamp((E_mic - β·E_ref) / E_mic, 0.12, 1)
 * β=1.2（回声参考略放大，防残余尖角），g 平滑相邻帧防水声。
 * d 无效或 ref 不足时原样拷贝返回。
 */
function subtract(mic, micRate, ref, refRate, dMs, beta) {
  const mf = Math.max(1, Math.floor(micRate / 50));
  const out = new Int16Array(mic.length);
  out.set(mic);
  if (dMs < 0 || !ref || ref.length < refRate / 10) return out;
  const b = (beta == null ? 1.2 : beta);
  const dFrames = Math.floor(dMs / FRAME_MS);
  const em = envelope(mic, mf);
  const refR = resample(ref, refRate, micRate, mic.length + dFrames * mf);
  const er = envelope(refR, mf);
  const n = Math.min(em.length - dFrames, er.length);
  if (n < 3) return out;
  let prev = 1.0;
  const g = new Float64Array(n);
  for (let i = 0; i < n; i++) {
    const eRef = er[i] * er[i];
    const eMic = em[i + dFrames] * em[i + dFrames];
    const gg = eMic <= 1e-12 ? 1.0 : Math.max(0.12, Math.min(1.0, (eMic - b * eRef) / eMic));
    prev = prev * 0.6 + gg * 0.4;                        // 帧间平滑
    g[i] = prev;
  }
  for (let i = 0; i < n; i++) {
    const base = (i + dFrames) * mf;
    const gi = g[i];
    for (let j = 0; j < mf && base + j < out.length; j++) {
      out[base + j] = Math.round(out[base + j] * gi);
    }
  }
  return out;
}

/**
 * 回声对消器：封装 ttsRing（播放参考环形缓冲）+ 周期对齐 + 逐帧掩蔽。
 * 用法（编排层）：
 *   下行每解出一段 PCM → gauge.pushRef(pcm, rate)
 *   上行每收到 mic 帧（拼好 ≥ 0.2s 的窗口）→ gauge.process(micWin, micRate, nowMs)
 * 对齐每 alignEveryMs（默认 300ms）重算一次；没对齐上（-1）原样返回。
 */
class EchoGauge {
  constructor(opts) {
    opts = opts || {};
    this.micRate = opts.micRate || 16000;
    this.refRate = opts.refRate || 24000;
    this.alignEveryMs = opts.alignEveryMs || 300;
    this.maxDelayMs = opts.maxDelayMs || 200;
    this.beta = opts.beta == null ? 1.2 : opts.beta;
    this.ringMs = opts.ringMs || 1000;                    // 参考保留 1s 足够 200ms 延迟搜索
    this._ring = [];                                      // [{pcm, rate}] 段队列
    this._ringSamples = 0;
    this._delayMs = -1;
    this._lastAlignMs = -1e15;
  }

  pushRef(pcm, rate) {
    if (!pcm || !pcm.length) return;
    this._ring.push({ pcm: pcm, rate: rate || this.refRate });
    this._ringSamples += pcm.length;
    const capMs = Math.ceil(this.ringMs * (rate || this.refRate) / 1000);
    while (this._ring.length && this._ringSamples > capMs * 2) {
      const seg = this._ring[0];
      const cut = seg.pcm.length - (capMs * 2 - this._ringSamples);
      if (cut > seg.pcm.length - 160) { this._ring.shift(); this._ringSamples -= seg.pcm.length; }
      else { this._ring[0] = { pcm: seg.pcm.subarray(Math.max(0, cut)), rate: seg.rate }; this._ringSamples -= Math.max(0, cut); }
      if (this._ringSamples <= capMs * 2) break;
    }
  }

  _refWindow(sampleLen) {
    // 取尾部对齐的等长窗口（最近的内容就是正在播的）
    let total = 0;
    const segs = [];
    for (let i = this._ring.length - 1; i >= 0 && total < sampleLen; i--) {
      const s = this._ring[i];
      const take = Math.min(s.pcm.length, sampleLen - total);
      segs.unshift({ pcm: s.pcm.subarray(s.pcm.length - take), rate: s.rate });
      total += take;
    }
    if (!segs.length) return null;
    const rate = segs[0].rate;
    const o = new Int16Array(total);
    let off = 0;
    for (const s of segs) { o.set(s.pcm, off); off += s.pcm.length; }
    return { pcm: o, rate: rate };
  }

  /** micWin: Int16Array（mic 率，建议 ≥0.3s）；nowMs 注入时钟 */
  process(micWin, nowMs) {
    // 参考窗取法（关键）：与 mic 窗【同时间跨度】的尾部对齐窗口——ring 尾=刚播的内容，
    // 窗长必须按采样率折算等时长（24k 参考对 16k mic 要 ×1.5），否则窗口起点错位，
    // alignedDelayMs 的 em[d+i]↔er0[i] 配对什么都对不上（D5b 实锤教训）。
    const refLen = Math.ceil(micWin.length * this.refRate / this.micRate);
    if (nowMs - this._lastAlignMs >= this.alignEveryMs) {
      this._lastAlignMs = nowMs;
      const ref = this._refWindow(refLen);
      this._delayMs = ref ? alignedDelayMs(micWin, this.micRate, ref.pcm, ref.rate, this.maxDelayMs) : -1;
    }
    if (this._delayMs < 0) return micWin;
    const ref = this._refWindow(refLen);
    if (!ref) return micWin;
    return subtract(micWin, this.micRate, ref.pcm, ref.rate, this._delayMs, this.beta);
  }

  get currentDelayMs() { return this._delayMs; }
}

/* ==================== 二、打断状态机（BargeGate） ==================== */

/**
 * 「先停后判」能量哨兵。纯状态机：调用方每收到一个 mic 帧调 onFrame(rms, nowMs)，
 * 播放生命周期调 ttsStart/ttsStop/exit；动作经 emit(action) 回调下发：
 *   {action:'hold'}          立即暂停出声（先停）
 *   {action:'resume'}        误触恢复出声
 *   {action:'abort'}         确认打断（编排层负责发 ws abort + 重启 listen + 清缓冲）
 *   {action:'voiced', ms}    哨兵累计人声时长（观测/调参用）
 * 参数（默认取 APK 现值）：
 *   hangoverMs=300     换气/字间停顿不清零累计
 *   confirmMs=400      hold 期累计够 400ms 人声即确认打断（v1.9.113 累计制）
 *   resumeAfterMs=1600 hold 期持续 1.6s 没确认打断 → 恢复播放
 *   dropInflightMs=1000 abort 后丢弃在途 TTS 帧时长
 *   freezeMs=1200      resume 后基线冻结学习时长
 *   floor=150 cap=4000 能量线钳位（16k Int16 RMS）；线 = max(floor, min(cap, base*3))
 */
class BargeGate {
  constructor(opts, emit) {
    opts = opts || {};
    this.o = {
      hangoverMs: opts.hangoverMs == null ? 300 : opts.hangoverMs,
      confirmMs: opts.confirmMs == null ? 400 : opts.confirmMs,
      resumeAfterMs: opts.resumeAfterMs == null ? 1600 : opts.resumeAfterMs,
      dropInflightMs: opts.dropInflightMs == null ? 1000 : opts.dropInflightMs,
      freezeMs: opts.freezeMs == null ? 1200 : opts.freezeMs,
      floor: opts.floor == null ? 150 : opts.floor,
      cap: opts.cap == null ? 4000 : opts.cap,
    };
    this.emit = emit || function () {};
    this.mode = 'idle';        // idle | talk | play
    this.hold = false;
    this.muted = false;
    this.mutedUntil = 0;
    this.dropUntil = 0;
    this.voicedMs = 0;
    this.lastLoudMs = -1e15;
    this.holdStartMs = 0;
    this.lastResumeMs = -1e15;
    this.base = this.o.floor / 3;   // 噪声基线 EMA（RMS）
    this.bargeGuard = false;        // 打断重入闸：并发触发只放一个
    this.dropSafetyMs = 0;          // 在途丢弃兑底阀（abort 后云端不停嘴的异常场景）
    this._lastFrameMs = 0;
  }

  ttsStart(nowMs) {
    // 静音与否只拦“出声”不拦状态机：若 muted 时提前 return，mode 停在 idle，
    // 解除静音后这一轮打断哨兵整个失效（APK 同口径：play 照进，发不收由编排层判）
    this.mode = 'play';
    this.hold = false;
    this.voicedMs = 0;
    this.lastLoudMs = -1e15;
  }

  ttsStop(nowMs) {
    this.mode = 'talk';
    this.hold = false;
    this.voicedMs = 0;
    this.bargeGuard = false;   // 一轮播报结束，重入闸复位
    // 云端收到 abort 后真停嘴了：在途丢弃窗闭合（v1.9.101 教训：固定 1s 窗后
    // 尾巴照常播完——用户听到“打断没用”；丢弃必须持续到 tts stop）
    if (this.dropUntil === Number.MAX_SAFE_INTEGER) this.dropUntil = 0;
  }

  /** 用户点“退下”：静音闸一直关到重新开听（unmute），不自动到期 */
  exit(nowMs, windowMs) {
    this.muted = true;
    // 参考语义：muted 直到下一次 doStartListening；固定 4s 窗后自开=“退下了还突然出声”旧 bug
    this.mutedUntil = windowMs == null ? Number.MAX_SAFE_INTEGER : nowMs + windowMs;
    this.mode = 'idle';
    this.hold = false;
  }

  unmute() { this.muted = false; this.mutedUntil = 0; }

  _checkMuted(nowMs) {
    if (this.muted && nowMs > this.mutedUntil) this.muted = false;
  }

  energyLine() {
    return Math.max(this.o.floor, Math.min(this.o.cap, this.base * 3));
  }

  shouldDropIncoming(nowMs) {
    if (this.dropUntil === Number.MAX_SAFE_INTEGER) {
      // 丢弃持续到 tts stop；12s 兑底阀防云端不发的异常把下行锁死
      if (nowMs > this.dropSafetyMs) { this.dropUntil = 0; return false; }
      return true;
    }
    return nowMs < this.dropUntil;
  }

  /**
   * 每 mic 帧调用。rms=该帧能量，dtMs=帧间隔（如 20/60ms），nowMs=注入时钟。
   * 返回本帧触发的动作数组（可能两个：先 hold 再 abort 罕见但合法）。
   */
  onFrame(rms, dtMs, nowMs) {
    this._checkMuted(nowMs);
    const acts = [];
    const line = this.energyLine();
    const voiced = rms > line;

    // 基线学习：非播放期 + 非人声帧 + resume 冻结窗外
    if (!voiced && nowMs - this.lastResumeMs > this.o.freezeMs) {
      this.base = this.base * 0.97 + rms * 0.03;
    }

    if (this.mode !== 'play' || this.muted) {
      // 未在播报：持续人声不触发先停；仅在 talk 空闲期帮外部判"该开始一轮 listen"（略）
      this.lastFrameMs = nowMs;
      return acts;
    }

    if (voiced) {
      // hangover：换气/字间停顿 300ms 内不清零（v1.9.112 实测教训）
      if (nowMs - this.lastLoudMs > this.o.hangoverMs && this.voicedMs > 0 && !this.hold) this.voicedMs = 0;
      if (!this.hold) {
        // ★ 先停后判：检测到人声立即暂停出声，不等任何判定
        this.hold = true;
        this.holdStartMs = nowMs;
        acts.push({ action: 'hold' });
      }
      this.lastLoudMs = nowMs;
      this.voicedMs += dtMs;
      this.emit({ action: 'voiced', ms: this.voicedMs });
      if (this.voicedMs >= this.o.confirmMs && !this.bargeGuard) {
        // 确认打断：重入闸只放一个（并发触发/云端会把连发的这一轮丢掉）
        this.bargeGuard = true;
        this.hold = false;
        this.voicedMs = 0;
        // abort 不是瞬时的：云端把被打断这段剩余音频继续推完，丢弃持续到 tts stop
        // （v1.9.101 教训：固定 1s 窗后尾巴照常播 →“打断没用”）
        this.dropUntil = Number.MAX_SAFE_INTEGER;
        this.dropSafetyMs = nowMs + 12000;
        acts.push({ action: 'abort' });
      }
    } else if (this.hold && nowMs - this.lastLoudMs > this.o.hangoverMs) {
      // 过线后又安静了：累计清零重新起算
      this.voicedMs = 0;
    }
    if (this.hold && nowMs - this.holdStartMs >= this.o.resumeAfterMs) {
      this.hold = false;
      this.voicedMs = 0;
      this.lastResumeMs = nowMs;
      acts.push({ action: 'resume' });
    }
    this.lastFrameMs = nowMs;
    return acts;
  }
}

module.exports = {
  FRAME_MS,
  envelope, resample, alignedDelayMs, subtract,
  EchoGauge, BargeGate,
};
