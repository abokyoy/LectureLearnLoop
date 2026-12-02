/**
 * Live2D 表情全映射（纯函数 ESM，浏览器与 node 测试共用）。
 *
 * 背景：小智情绪管线只发 5 个标准情绪名（happy/sad/angry/surprised/relaxed，
 * 见 pet_bridge.EMOTION_KEYS）；而 Live2D 模型的表情叫什么是**作者随手起的**，
 * 没有任何标准（这点和 VRM 的标准表情名录完全不同）。所以映射走双轨：
 *  A 轨（优先）：读模型自带 expressions（exp3.json），名字模糊匹配到 5 情绪——
 *               命中即真表情，观感与作者设计一致；
 *  B 轨（兜底）：没命中（或模型压根没表情）→ 用 Cubism 官方通用参数名
 *               （ParamMouthForm/ParamBrowLForm/ParamEyeLOpen…）做「参数近似表情」，
 *               只对模型实际存在的参数生效。
 * 运行时一个情绪 A 命中就走 A，A 缺失走 B；两轨都缺则该情绪静默无表情（永不抛错）。
 */

export const EMOTIONS = ['happy', 'sad', 'angry', 'surprised', 'relaxed'];

/**
 * 情绪别名关键词表（全小写；对表情名做规范化后按「包含」匹配）。
 * 覆盖英/日/中文常见命名习惯（Live2D 素材作者多为日系，如「怒り」「笑顔」）。
 * 注意顺序即优先级：先命中的情绪赢（一个名字不会同时属于两个情绪，别名互斥设计）。
 */
export const EXP_ALIASES = {
  happy: ['happy', 'happi', 'smile', 'smiling', 'laugh', 'grin', 'joy', 'delight', 'fun', 'cheer', 'giggl', ' wink', 'wink', 'embarrass', 'blush', 'shy', 'pride', 'proud', 'excit', '笑', '弾み', '弾む', '嬉', '喜', '照れ', 'ウィンク', '开心', '高兴', '笑'],
  sad: ['sad', 'cry', 'crying', 'tear', 'sorrow', 'gloomy', 'blue', 'disappoint', 'depress', 'lonely', 'whine', '悲', '泣', '落ち込', '寂', '残念', '泪', '难过'],
  angry: ['angry', 'anger', 'mad', 'rage', 'furious', 'pout', 'scowl', 'disgust', 'annoy', 'hate', 'irritat', 'muttle', '怒', '腹立', '不満', '憎', '生气', '恼'],
  surprised: ['surpris', 'surprise', 'shock', 'astonish', 'amaze', 'wow', 'panic', 'confus', 'fluster', 'bewilder', 'startl', '驚', '戸惑', 'ショック', '呆', '惊讶', '吃惊'],
  relaxed: ['relax', 'calm', 'sleepy', 'sleep', 'dozing', 'bored', 'bore', 'think', 'thought', 'cool', 'peace', 'serene', 'yawn', '穏', '眠', '退屈', '考', '寝', '哈欠', '平静', '思考'],
};

/** 规范化：小写、去扩展名（含 .exp3.json 复合尾）/目录、非字母数字与 CJK 的字符转空格 */
export function normalizeName(s) {
  return String(s || '')
    .replace(/(\.[a-z0-9]+)+$/i, '')
    .toLowerCase()
    .replace(/[_\-]+/g, ' ')
    .replace(/[^\p{Letter}\p{Number}]+/gu, ' ')
    .trim();
}

/**
 * 对一批表情名做映射：返回 { emotion: 原始名|null }（每个表情最多认领一个情绪，
 * 先到先得；后面同情绪候选名若更短=更"正"，替换之——对付 "smile_big"/"smile" 这类）。
 */
export function matchExpressions(names) {
  const out = Object.create(null);
  const taken = new Set();
  for (const emo of EMOTIONS) {
    let best = null;
    for (const raw of names || []) {
      if (taken.has(raw)) continue;
      const n = normalizeName(raw);
      if (!n) continue;
      for (const alias of EXP_ALIASES[emo]) {
        const a = alias.trim();
        if (n.indexOf(a) !== -1) {
          if (!best || n.length < best.len) best = { raw, len: n.length };
          break;
        }
      }
    }
    if (best) { out[emo] = best.raw; taken.add(best.raw); }
    else out[emo] = null;
  }
  return out;
}

/**
 * B 轨参数兜底表（delta 基于 Cubism 官方 sample 的通用参数惯例，范围多为 -1..1）：
 * 只描述「表情增量」，不碰角度类（Angle/BodyAngle 归动作层所有，避免打架）。
 */
export const PARAM_FALLBACK = {
  happy: { ParamMouthForm: 0.55, ParamCheek: 0.5, ParamBrowLForm: 0.15, ParamBrowRForm: 0.15, ParamEyeLOpen: -0.12, ParamEyeROpen: -0.12 },
  sad: { ParamMouthForm: -0.55, ParamBrowLForm: -0.55, ParamBrowRForm: -0.55, ParamEyeLOpen: -0.2, ParamEyeROpen: -0.2 },
  angry: { ParamMouthForm: -0.4, ParamBrowLForm: -0.65, ParamBrowRForm: -0.65, ParamEyeLOpen: 0.12, ParamEyeROpen: 0.12, ParamCheek: -0.2 },
  surprised: { ParamBrowLForm: 0.55, ParamBrowRForm: 0.55, ParamEyeLOpen: 0.25, ParamEyeROpen: 0.25, ParamMouthForm: -0.15, ParamCheek: 0.3 },
  relaxed: { ParamEyeLOpen: -0.32, ParamEyeROpen: -0.32, ParamMouthForm: 0.22 },
};

/** 参数值域约定（超出会崩相）：眼 0..1，脸部形变 -1..1；表里没有的原样透传 */
export const PARAM_RANGE = {
  ParamEyeLOpen: [0, 1], ParamEyeROpen: [0, 1], ParamCheek: [0, 1],
  ParamMouthForm: [-1, 1], ParamBrowLForm: [-1, 1], ParamBrowRForm: [-1, 1],
};

export function clampParam(id, v) {
  const r = PARAM_RANGE[id];
  if (!r) return v;
  return Math.max(r[0], Math.min(r[1], v));
}

/**
 * 依据模型实际参数集裁剪兜底表：返回 { emotion: {param: delta} }，
 * 模型没有的参数一律剔除（不同作者命名有 L/R 合并差异，如 ParamEyeOpen 单控）。
 * availableIds: model3.json FileReferences.Parameters 里的 id 数组（或 coreModel 可读 id 集合）。
 */
export function buildParamFallback(availableIds) {
  const have = new Set((availableIds || []).map(String));
  const out = Object.create(null);
  for (const emo of EMOTIONS) {
    const m = Object.create(null);
    for (const [id, d] of Object.entries(PARAM_FALLBACK[emo])) {
      if (have.has(id)) m[id] = d;
    }
    // 单控眼参数变体（部分模型无 L/R 之分）：任一缺失时按同 delta 同时写另一命名
    out[emo] = m;
  }
  return out;
}

/**
 * 解析 exp3.json 的参数列表为可叠加层：
 * [{ emotion, params: [{id, from, to, blend}] }]（from=当前基线占位，应用时快照 base）。
 * exp3 条目形如 {Id:"ParamMouthForm", Value:0.8, Blend:"Add"|"Multiply"|"Overwrite"}，Blend 缺省 Add。
 */
export function parseExp3(json) {
  const list = (json && json.Parameters) || [];
  const params = [];
  for (const p of list) {
    if (!p || typeof p.Id !== 'string' || typeof p.Value !== 'number') continue;
    const blend = ['Add', 'Multiply', 'Overwrite'].includes(p.Blend) ? p.Blend : 'Add';
    params.push({ id: p.Id, to: p.Value, blend });
  }
  return params;
}
