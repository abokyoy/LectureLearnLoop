/**
 * xz_mic_probe.js —— 麦克风探测评分纯函数（无 DOM 依赖）
 *
 * 用途：语音窗「设备检测」并行采集各候选麦克风后，用物理信号质量给每个设备打分，
 * 帮用户挑出"念一句话录得最清楚"的设备。判定全部本地完成，不走语音识别。
 *
 * 双形态导出：页面 <script src> 挂 window.XzMicProbe；node 测试 require 本模块。
 *
 * 评分模型（总分 100，一票否决"静音设备"）：
 *   响度 60 分：说话段 RMS 落在健康区间 [0.02, 0.40] 得满分，过轻线性衰减；
 *   信噪比 25 分：说话 RMS / 底噪 RMS，>=20 倍满分，<=3 倍 0 分（对数插值）；
 *   频段 15 分：300~3400Hz 人声频段能量占比，>=0.35 满分，<=0.10 0 分；
 *   爆音惩罚：削顶采样占比 > 2% 扣 40 分；
 *   没声音：说话段 RMS < 0.004（虚拟麦送 0 帧的典型形态）直接 0 分不推荐。
 */
'use strict';

/* ---------- 阶段一：帧级统计（页面对 AnalyserNode 时域数据逐块调用） ---------- */
function frameStats(f32) {
  let sum = 0, peak = 0, clip = 0;
  const n = f32.length;
  for (let i = 0; i < n; i++) {
    const v = f32[i];
    sum += v * v;
    const a = v < 0 ? -v : v;
    if (a > peak) peak = a;
    if (a >= 0.98) clip++;
  }
  return { rms: Math.sqrt(sum / Math.max(1, n)), peak, clip, n };
}

/* ---------- 阶段二：人声频段能量占比（频域，getByteFrequencyData 原始字节） ---------- */
// binHz = sampleRate / fftSize；统计 [300, 3400]Hz 区间能量占全谱比例，0~1
function voiceBandRatio(byteFreq, sampleRate, fftSize) {
  const binHz = sampleRate / fftSize;
  const lo = Math.max(1, Math.floor(300 / binHz));
  const hi = Math.min(byteFreq.length - 1, Math.ceil(3400 / binHz));
  let total = 0, voice = 0;
  for (let i = 0; i < byteFreq.length; i++) {
    const e = byteFreq[i] * byteFreq[i]; // 幅值平方作能量近似（同为对数刻度换算，比例可用）
    total += e;
    if (i >= lo && i <= hi) voice += e;
  }
  return total > 0 ? voice / total : 0;
}

/* ---------- 阶段三：综合评分（纯函数，可单测） ---------- */
// feats = { noiseRms, speechRms, speechPeak, clipRatio, voiceBandRatio }
// 返回 { score, level, reason }  level: 'good'|'ok'|'poor'|'silent'|'bad'
function scoreMic(feats) {
  const f = feats || {};
  const sr = Number(f.speechRms) || 0;
  const nr = Number(f.noiseRms) || 0;
  const cr = Number(f.clipRatio) || 0;
  const vb = Number(f.voiceBandRatio) || 0;

  // 一票否决：完全没声音（虚拟麦/被禁用设备送 0 帧）
  if (sr < 0.004) {
    return { score: 0, level: 'silent', reason: '没听到声音，疑似虚拟设备或未正常工作' };
  }

  // 响度 60 分：[0.02, 0.40] 满分；过轻按对数从 0 爬到 60；过重缓降（最多扣 20）
  let loud = 60;
  if (sr < 0.02) {
    // 0.004→0 分, 0.02→60 分，按 log 比例（感知响度近似对数）
    const t = Math.log(sr / 0.004) / Math.log(0.02 / 0.004);
    loud = 60 * Math.max(0, Math.min(1, t));
  } else if (sr > 0.40) {
    loud = Math.max(40, 60 - (sr - 0.40) * 100);
  }

  // 信噪比 25 分：[3, 20] 倍对数插值
  const snr = sr / Math.max(nr, 1e-5);
  let snrScore = 25;
  if (snr <= 3) snrScore = 0;
  else if (snr < 20) snrScore = 25 * (Math.log(snr / 3) / Math.log(20 / 3));

  // 人声频段 15 分：[0.10, 0.35] 线性
  let band = 15;
  if (vb <= 0.10) band = 0;
  else if (vb < 0.35) band = 15 * ((vb - 0.10) / 0.25);

  let score = loud + snrScore + band;
  // 爆音惩罚：削顶占比 > 2% 扣 40
  if (cr > 0.02) score -= 40;
  score = Math.max(0, Math.round(score));

  let level = 'poor', reason = '音质一般，可考虑换个位置或设备';
  // good 需三项基本都过关（85+）：单靠响度+频段碰到的 75 分不能算"很清楚"
  if (score >= 85 && cr <= 0.02) { level = 'good'; reason = '声音清楚、音量合适'; }
  else if (score >= 40) {
    level = 'ok';
    reason = (cr > 0.02) ? '有声音但偏吵（音量过大出现爆音）'
      : (snrScore < 12) ? '有声音但底噪偏大'
      : (loud < 30) ? '有声音但音量偏小'
      : '基本可用';
  } else if (cr > 0.02) { level = 'poor'; reason = '音量过大、失真明显'; }
  return { score, level, reason };
}

/* ---------- 排名：按分降序，静音设备沉底 ---------- */
function rankResults(list) {
  return (list || []).slice().sort((a, b) => b.score - a.score);
}

const XzMicProbe = { frameStats, voiceBandRatio, scoreMic, rankResults };

// UMD 双形态：node 测试 require / 页面挂全局
if (typeof module !== 'undefined' && module.exports) {
  module.exports = XzMicProbe;
}
if (typeof window !== 'undefined') {
  window.XzMicProbe = XzMicProbe;
}
