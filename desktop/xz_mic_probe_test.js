/**
 * xz_mic_probe_test.js —— 麦克风探测评分纯函数断言测试（node 直接跑，无 DOM）
 * 覆盖：帧统计 / 人声频段占比 / 综合评分五档形态 / 排名 / 端到端合成信号
 * 口径（2026-11-07 与方案对齐）：静音一票否决、爆音重罚、good 需 85+ 且无削顶。
 */
'use strict';
const assert = require('assert');
const P = require('./xz_mic_probe.js');

let pass = 0, fail = 0;
function ok(cond, name) {
  if (cond) { pass++; console.log('PASS ' + name); }
  else { fail++; console.log('FAIL ' + name); }
}

// 合成信号工具
function sine(amp, freq, n, sr) {
  const a = new Float32Array(n);
  for (let i = 0; i < n; i++) a[i] = amp * Math.sin(2 * Math.PI * freq * i / sr);
  return a;
}
function noiseSig(amp, n) {
  const a = new Float32Array(n);
  for (let i = 0; i < n; i++) a[i] = (Math.random() * 2 - 1) * amp;
  return a;
}

/* ---------- P1 帧统计 ---------- */
{
  const s = P.frameStats(sine(0.2, 440, 4800, 48000));
  ok(Math.abs(s.rms - 0.2 / Math.SQRT2) < 0.005, 'P1a sine rms ~ amp/sqrt2');
  ok(s.peak > 0.19 && s.peak <= 0.201, 'P1b sine peak ~ amp');
  ok(s.clip === 0, 'P1c no clip below full scale');
  const c = P.frameStats(sine(1.0, 1000, 4800, 48000)); // 顶满幅：|v|>=0.98 的样本占比约 6%
  ok(c.clip > 0, 'Pd full-scale sine registers clips');
  const z = P.frameStats(new Float32Array(1000));
  ok(z.rms === 0 && z.peak === 0, 'P1e silence frame stats zero');
}

/* ---------- P2 人声频段占比 ---------- */
{
  const fftSize = 2048, sr = 48000, bins = fftSize / 2;
  const binHz = sr / fftSize; // ≈23.44
  const voiceBin = Math.round(1000 / binHz); // 1kHz 落人声段
  const fd1 = new Uint8Array(bins); fd1[voiceBin] = 200;
  ok(P.voiceBandRatio(fd1, sr, fftSize) > 0.9, 'P2a tone at 1kHz mostly in voice band');
  const fd2 = new Uint8Array(bins); fd2[Math.round(12000 / binHz)] = 200;
  ok(P.voiceBandRatio(fd2, sr, fftSize) < 0.05, 'P2b tone at 12kHz outside voice band');
  ok(P.voiceBandRatio(new Uint8Array(bins), sr, fftSize) === 0, 'P2c empty spectrum -> 0');
}

/* ---------- P3 综合评分五档 ---------- */
{
  const r = P.scoreMic({ noiseRms: 0, speechRms: 0, speechPeak: 0, clipRatio: 0, voiceBandRatio: 0 });
  ok(r.score === 0 && r.level === 'silent', 'P3a silent device rejected');

  const g = P.scoreMic({ noiseRms: 0.001, speechRms: 0.10, speechPeak: 0.3, clipRatio: 0, voiceBandRatio: 0.5 });
  ok(g.score >= 95 && g.level === 'good', 'P3b clean loud speech -> good');

  const q = P.scoreMic({ noiseRms: 0.001, speechRms: 0.005, speechPeak: 0.02, clipRatio: 0, voiceBandRatio: 0.5 });
  ok(q.score < 40, 'P3c too quiet -> low score');

  const n = P.scoreMic({ noiseRms: 0.05, speechRms: 0.10, speechPeak: 0.3, clipRatio: 0, voiceBandRatio: 0.5 });
  ok(n.score < 85 && n.reason.indexOf('底噪') >= 0, 'P3d noisy floor cannot claim good');

  const b = P.scoreMic({ noiseRms: 0.001, speechRms: 0.50, speechPeak: 1.0, clipRatio: 0.05, voiceBandRatio: 0.4 });
  ok(b.score < 85 && b.reason.indexOf('爆音') >= 0, 'P3e clipping punished');
}

/* ---------- P4 排名 ---------- */
{
  const list = [{ score: 10 }, { score: 90 }, { score: 50 }];
  const rk = P.rankResults(list);
  ok(rk[0].score === 90 && rk[2].score === 10, 'P4 rank descending by score');
  ok(list.length === 3 && list[0].score === 10, 'P4b rank does not mutate input order');
}

/* ---------- P5 端到端：三设备同信号流对比（好麦/安静虚拟麦/嘈杂麦） ---------- */
{
  function featsOf(speechSig, noiseFloor) {
    const acc = { nzSum: 0, nzCnt: 0, spSq: 0, spCnt: 0, clip: 0, n: 0, vbSum: 0, vbCnt: 0 };
    const sr = 48000, frame = 4800;
    // 底噪段 1.2s
    for (let k = 0; k < 12; k++) {
      const st = P.frameStats(noiseFloor(k));
      acc.nzSum += st.rms; acc.nzCnt++;
    }
    // 说话段 4.5s
    for (let k = 0; k < 45; k++) {
      const seg = speechSig(k, frame, sr);
      const st = P.frameStats(seg);
      acc.spSq += st.rms * st.rms; acc.spCnt++;
      acc.clip += st.clip; acc.n += st.n;
      // 人声频段：用 1kHz 正弦构造频谱近似（好麦能量在人声带，噪声麦铺满全带）
      const fd = new Uint8Array(1024);
      const voiceBin = Math.round(1000 / (sr / 2048));
      fd[voiceBin] = 180;
      if (k % 3 === 0) for (let i = 1; i < 500; i++) fd[i] = 60; // 噪声轮次宽带能量
      acc.vbSum += P.voiceBandRatio(fd, sr, 2048); acc.vbCnt++;
    }
    return {
      noiseRms: acc.nzSum / acc.nzCnt,
      speechRms: Math.sqrt(acc.spSq / acc.spCnt),
      speechPeak: 0.3,
      clipRatio: acc.clip / acc.n,
      voiceBandRatio: acc.vbSum / acc.vbCnt,
    };
  }
  const good = P.scoreMic(featsOf((k, f, s) => sine(0.15, 300, f, s), (k) => noiseSig(0.001, 4800)));
  const virt = P.scoreMic(featsOf((k, f) => new Float32Array(f), (k) => new Float32Array(4800)));
  const noisy = P.scoreMic(featsOf((k, f, s) => sine(0.15, 300, f, s), (k) => noiseSig(0.05, 4800)));
  ok(good.level === 'good', 'P5a good mic ranks good end-to-end');
  ok(virt.score === 0 && virt.level === 'silent', 'P5b silent virtual mic rejected end-to-end');
  ok(noisy.score < good.score, 'P5c noisy-floor mic scores below clean mic');
  const rk = P.rankResults([
    { label: 'noisy', score: noisy.score }, { label: 'virt', score: virt.score }, { label: 'good', score: good.score },
  ]);
  ok(rk[0].label === 'good' && rk[2].label === 'virt', 'P5d end-to-end ranking puts best first, silent last');
}

console.log('RESULT ' + pass + '/' + (pass + fail) + (fail ? ' FAIL=' + fail : ' ALL PASS'));
process.exit(fail ? 1 : 0);
