/**
 * Live2D 渲染引擎（pet://local 页，ESM）——宠物双引擎之一（另一条腿是 VRM/three）。
 *
 * 分工纪律：本模块只管「把一个 .model3.json 模型画出来并按共享状态动」；
 * 窗口/事件/气泡/拖动/注册表全在 pet_render.js + pet_bridge.js，两引擎同一套
 * __petDebug 契约（S.expr/S.jaw/S.ready/S.model...），E2E 断言无需区分引擎。
 *
 * 表情全映射（2026-11-29 用户裁定「直接冲全映射」）：
 *  - A 轨：模型自带 exp3 表情按名字模糊匹配 5 情绪（pet_l2d_map.matchExpressions），
 *    命中者逐参数叠加，Add/Multiply/Overwrite 三种 blend 语义按官方 exp3 规范实现，
 *    权重由共享层（情绪到期、surprised×0.5 之类）驱动 0.12s 平滑——等价于 VRM 侧
 *    expressionManager 的自定义权重缓动，不走框架 expression() 的黑盒淡入淡出。
 *  - B 轨：没匹配到的情绪用 Cubism 通用参数（ParamMouthForm、ParamBrow..Form、ParamEye..Open 等）
 *    做近似表情，只对模型实际存在的参数生效。
 *  - 口型 ParamMouthOpenY、眨眼 ParamEyeLOpen/ROpen、头部/身体角度、呼吸：
 *    全部「读基线 + 叠加」在 model.update 之后写回（本层拥有这些参数的最终值）。
 *
 * vendor 三件套按需动态注入（默认 VRM 用户零额外开销）：
 *  live2dcubismcore → pixi → pixi-live2d-display(cubism4 UMD, 挂 PIXI.live2d)。
 */
import {
  EMOTIONS, matchExpressions, buildParamFallback, parseExp3, clampParam,
} from './pet_l2d_map.mjs';

const VENDOR_BASE = 'pet://local/pet_vendor/live2d/';
const SCRIPTS = ['live2dcubismcore.min.js', 'pixi.min.js', 'pixi-live2d-display.min.js'];

let _libsPromise = null;
function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = src;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error('script fail: ' + src));
    document.head.appendChild(s);
  });
}
/** 顺序注入三个 vendor 脚本（幂等：已加载的直接跳过） */
export function ensureLibs() {
  if (!_libsPromise) {
    _libsPromise = (async () => {
      for (const f of SCRIPTS) {
        if (f === 'live2dcubismcore.min.js' && window.Live2DCubismCore) continue;
        if (f === 'pixi.min.js' && window.PIXI) continue;
        if (f === 'pixi-live2d-display.min.js' && window.PIXI && window.PIXI.live2d) continue;
        await loadScript(VENDOR_BASE + f);
      }
      if (!window.PIXI || !window.PIXI.live2d || !window.Live2DCubismCore) {
        throw new Error('live2d libs unavailable');
      }
    })();
    _libsPromise.catch(() => { _libsPromise = null; }); // 失败可重试（网络抖动）
  }
  return _libsPromise;
}

function rand(a, b) { return a + Math.random() * (b - a); }

/**
 * 创建引擎实例。opts: { mountEl, S(__petDebug 对象), getWant():{expr,exprW,jawLevel,speaking,lesson} }
 * 返回 { kind, load(url), tick(dt, now), destroy(), playRandomMotion(), headTop(), resize(w,h), info() }
 */
export function createL2DEngine(opts) {
  const { mountEl, S, getWant } = opts;
  let app = null;        // PIXI.Application
  let model = null;
  let base = Object.create(null);    // 参数基线（未叠加态） id -> value
  let ranges = Object.create(null);  // id -> [min,max]（native core 提供）
  let exists = new Set();            // 模型实际存在的参数 id
  let expLayers = Object.create(null);  // emotion -> [{id,to,blend}]（A 轨命中）
  let expNames = Object.create(null);   // emotion -> 模型内表情原始名
  let fallback = Object.create(null);   // emotion -> {param: delta}（B 轨）
  let motionGroups = [];
  let idleGroup = '';
  const curW = Object.create(null);     // 每情绪当前权重（0.12s 平滑）
  let jawCur = 0;
  let blinkPhase = -1, nextBlinkAt = 0;
  let anglePhX = 0, anglePhZ = 0, bodyPh = 0, breathPh = 0;
  let nextMotionAt = 0, lastGroup = '';
  let mouthId = '', eyeLId = '', eyeRId = '';

  function want() { try { return getWant() || {}; } catch (e) { return {}; } }

  async function load(url) {
    await ensureLibs();
    destroyInner(false);
    const w = mountEl.clientWidth || 260, h = mountEl.clientHeight || 300;
    app = new window.PIXI.Application({
      width: w, height: h, backgroundAlpha: 0, antialias: false,
      autoStart: true, powerPreference: 'low-power',
    });
    app.view.style.position = 'absolute';
    app.view.style.inset = '0';
    app.view.style.width = '100%';
    app.view.style.height = '100%';
    mountEl.appendChild(app.view);

    model = await window.PIXI.live2d.Live2DModel.from(url);
    // 布局：底部锚定（脚贴窗底、菜单条上留 42px），高占 82%，不横向溢出
    layout(w, h);
    app.stage.addChild(model);

    // —— 参数能力面：existence + 基线 + 值域（native core 的 parameters 数组）
    const cm = model.internalModel && model.internalModel.coreModel;
    if (!cm) throw new Error('no coreModel');
    try {
      const ps = cm.parameters || (cm.getModel && cm.getModel().parameters) || [];
      for (const p of ps) {
        exists.add(p.id);
        if (Number.isFinite(p.minimumValue) && Number.isFinite(p.maximumValue)) {
          ranges[p.id] = [p.minimumValue, p.maximumValue];
        }
      }
    } catch (e) { /* 拿不到就按空集合，后续全走「参数存在才写」保守路径 */ }
    for (const id of exists) {
      let v = Number.NaN;
      try { v = cm.getParameterValueById(id, Number.NaN); } catch (e) {}
      if (Number.isFinite(v)) base[id] = v;
    }
    mouthId = pick(['ParamMouthOpenY', 'ParamMouth.Open']);
    eyeLId = pick(['ParamEyeLOpen']);
    eyeRId = pick(['ParamEyeROpen']);
    const eyeSingle = eyeLId || eyeRId ? '' : pick(['ParamEyeOpen']);

    // —— A 轨：exp3 表情
    const settings = model.internalModel.settings || {};
    const exprList = (settings.expressions && settings.expressions.length
      ? settings.expressions
      : (settings.fileReferences && settings.fileReferences.Expressions) || []);
    const names = [];
    const nameToFile = Object.create(null);
    for (const ex of exprList) {
      const nm = (ex && (ex.Name || ex.name || ex.Id || ex.id)) || '';
      const fl = (ex && (ex.File || ex.file)) || (nm ? nm + '.exp3.json' : '');
      if (nm && fl) { names.push(nm); nameToFile[nm] = fl; }
    }
    expNames = matchExpressions(names);
    const dir = url.slice(0, url.lastIndexOf('/') + 1);
    for (const emo of EMOTIONS) {
      const nm = expNames[emo];
      if (!nm) { curW[emo] = 0; continue; }
      try {
        const resp = await fetch(dir + encodeURIComponent(nameToFile[nm]));
        if (resp.ok) expLayers[emo] = parseExp3(await resp.json());
      } catch (e) { /* A 轨缺料 → 该情绪自动滑落到 B 轨 */ }
    }
    // —— B 轨：参数兜底（只留模型真有的参数；单控眼变体名也接上）
    fallback = buildParamFallback(Array.from(exists));
    if (eyeSingle) {
      for (const emo of EMOTIONS) {
        if (!exists.has('ParamEyeLOpen') && !exists.has('ParamEyeROpen')) {
          if (fallback[emo] && (fallback[emo].ParamEyeLOpen != null)) fallback[emo][eyeSingle] = fallback[emo].ParamEyeLOpen;
        }
      }
    }
    // —— 动作组（炫耀/待机轮播用）
    motionGroups = Object.keys((settings.motionGroups) || {});
    idleGroup = motionGroups.find((g) => /^idle$/i.test(g)) || '';
    nextMotionAt = performance.now() + rand(6000, 12000);

    S.engine = 'live2d';
    S.l2dInfo = {
      exprs: expNames,
      matched: EMOTIONS.filter((e) => !!expLayers[e] && expLayers[e].length).length,
      fbParams: EMOTIONS.reduce((n, e) => n + Object.keys(fallback[e] || {}).length, 0),
      motions: motionGroups,
      params: exists.size,
    };
    return true;
  }

  function pick(alts) {
    for (const id of alts) if (exists.has(id)) return id;
    return '';
  }

  function layout(w, h) {
    if (!model) return;
    const BOTTOM = 42, FRAC = 0.82;
    const targetH = (h - BOTTOM) * FRAC;
    model.anchor && model.anchor.set(0.5, 1);
    const nw = model.width || 1, nh = model.height || 1;
    const s = Math.min(targetH / nh, (w * 0.95) / nw);
    model.scale.set(s);
    model.x = w / 2;
    model.y = h - BOTTOM;
  }

  function resize(w, h) {
    if (!app) return;
    app.renderer.resize(w, h);
    layout(w, h);
  }

  /** 头顶窗口像素坐标（气泡锚定用；Live2D 无骨节点，按包围盒顶取） */
  function headTop() {
    if (!model || !mountEl) return null;
    const rect = mountEl.getBoundingClientRect();
    return { x: rect.width / 2, y: rect.height - (model.y - model.height * 0.92), w: rect.width, h: rect.height };
  }

  function has(id) { return !!id && exists.has(id); }
  function readB(id) { const b = base[id]; return Number.isFinite(b) ? b : 0; }
  function writeP(cm, id, v) {
    const r = ranges[id];
    if (r) v = Math.max(r[0], Math.min(r[1], v));
    v = clampParam(id, v);
    try { cm.setParameterValueById(id, v); } catch (e) {}
  }

  /** 每帧：情绪/口型/眨眼平滑叠加 → 一次性写回所有被拥有的参数 */
  function tick(dt, now) {
    if (!model) return;
    const cm = model.internalModel.coreModel;
    const st = want();
    // 1) 情绪权重（0.12s 指数平滑，与 VRM applyExpressions 同时间常数）
    const k = 1 - Math.exp(-dt / 0.12);
    const touched = Object.create(null); // id -> {add,mul,overTo,overW}
    for (const emo of EMOTIONS) {
      const tgt = st.expr === emo ? (st.exprW || 0) : 0;
      curW[emo] = (curW[emo] || 0) + (tgt - (curW[emo] || 0)) * k;
      if (curW[emo] < 0.002) { curW[emo] = 0; continue; }
      const ops = expLayers[emo];
      if (ops && ops.length) {
        for (const op of ops) {
          const o = touched[op.id] || (touched[op.id] = { add: 0, mul: 1, overTo: 0, overW: 0 });
          if (op.blend === 'Add') o.add += curW[emo] * op.to;
          else if (op.blend === 'Multiply') o.mul *= (1 - curW[emo] + curW[emo] * op.to);
          else if (curW[emo] > o.overW) { o.overW = curW[emo]; o.overTo = op.to; }
        }
      } else {
        const m = fallback[emo] || {};
        for (const id in m) {
          const o = touched[id] || (touched[id] = { add: 0, mul: 1, overTo: 0, overW: 0 });
          o.add += curW[emo] * m[id];
        }
      }
    }
    // 2) 口型（attack/release 时间常数与 VRM 侧一致）
    const jl = Math.max(0, Math.min(1, Number(st.jawLevel) || 0));
    const tau = jl > jawCur ? 0.04 : 0.16;
    jawCur += (jl - jawCur) * (1 - Math.exp(-dt / tau));
    if (jawCur < 0.001) jawCur = 0;
    S.jaw = jawCur;
    // 3) 眨眼（happy 高权重时笑眼抑制，同 VRM 口径）
    if (now >= nextBlinkAt && blinkPhase < 0) blinkPhase = 0;
    let blinkF = 1;
    if (blinkPhase >= 0) {
      blinkPhase += dt / 0.15;
      const closed = blinkPhase < 0.5 ? blinkPhase * 2 : (1 - blinkPhase) * 2;
      blinkF = 1 - Math.max(0, Math.min(1, closed)) * (1 - 0.5 * (curW.happy || 0));
      if (blinkPhase >= 1) { blinkPhase = -1; nextBlinkAt = now + rand(2500, 6000); }
    }
    // 4) 行为层角度/呼吸（相位累加振荡器——sin(t*f) 频率渐变会逐帧乱抖，历史教训）
    const speaking = !!st.speaking || jawCur > 0.02;
    const actK = speaking ? 1 : 0.45;
    anglePhZ += 0.55 * dt; anglePhX += 0.4 * dt; bodyPh += 1.7 * dt; breathPh += 1.6 * dt;
    const aZ = Math.sin(anglePhZ) * 3.2 * actK;
    const aX = Math.sin(anglePhX) * 2.4 * actK;
    const aY = speaking ? Math.sin(anglePhX * 5.1) * 1.8 : 0;
    const bodyX = speaking ? Math.sin(bodyPh) * 2.2 : Math.sin(bodyPh * 0.5) * 0.8;
    const breathV = Math.sin(breathPh) * 0.12;
    // 5) 统一写回：表情叠加 ∪ 口型 ∪ 眨眼 ∪ 角度 ∪ 呼吸（只写存在的参数；
    //    mouth/eye 由下方专属块统一终写，通用循环跳过免双写——评审 Minor-5）
    for (const id in touched) {
      if (!has(id) || id === mouthId || id === eyeLId || id === eyeRId) continue;
      const o = touched[id];
      let v = readB(id);
      v = v * o.mul + o.add;
      if (o.overW > 0) v = v + o.overW * (o.overTo - v);
      writeP(cm, id, v);
    }
    if (mouthId && has(mouthId)) {
      const o = touched[mouthId];
      let v = o ? (readB(mouthId) * o.mul + o.add) : readB(mouthId);
      if (o && o.overW > 0) v = v + o.overW * (o.overTo - v);
      writeP(cm, mouthId, Math.max(jawCur, Math.min(1, v + jawCur * 0.6)));
    }
    for (const eid of [eyeLId, eyeRId]) {
      if (!eid || !has(eid)) continue;
      const o = touched[eid];
      let v = o ? (readB(eid) * o.mul + o.add) : readB(eid);
      if (o && o.overW > 0) v = v + o.overW * (o.overTo - v);
      writeP(cm, eid, v * blinkF);
    }
    const angles = { ParamAngleZ: aZ, ParamAngleX: aX, ParamAngleY: aY, ParamBodyAngleX: bodyX, ParamBreath: breathV };
    for (const id in angles) {
      if (!has(id) || touched[id]) continue; // 表情层已接管的参数不重复写
      writeP(cm, id, readB(id) + angles[id] * (id === 'ParamBreath' ? 1 : 1));
    }
    // 6) 动作层：idle 组轮播（说话时不打断情绪表达，静默期才排新动作）
    if (motionGroups.length && now >= nextMotionAt && !speaking) {
      nextMotionAt = now + rand(10000, 18000);
      playRandomMotion(true);
    }
  }

  /** 播一个动作组（auto=true 时偏 idle 常驻组）；返回组名或 '' */
  function playRandomMotion(auto) {
    if (!model || !motionGroups.length) return '';
    let pool = motionGroups;
    if (auto && idleGroup) { try { model.motion(idleGroup); } catch (e) {} return idleGroup; }
    if (pool.length > 1) pool = pool.filter((g) => g !== lastGroup);
    const g = pool[(Math.random() * pool.length) | 0];
    lastGroup = g;
    try { model.motion(g); } catch (e) { return ''; }
    return g;
  }

  function destroyInner(keepMount) {
    try { if (model) { model.destroy && model.destroy({ texture: true, baseTexture: true }); } } catch (e) {}
    model = null;
    try { if (app) app.destroy(true, { children: true, texture: true, baseTexture: true }); } catch (e) {}
    app = null;
    if (!keepMount && mountEl) mountEl.innerHTML = '';
    exists = new Set(); base = Object.create(null); ranges = Object.create(null);
    expLayers = Object.create(null); fallback = Object.create(null); motionGroups = []; idleGroup = '';
  }
  function destroy() { destroyInner(false); S.engine = 'vrm'; S.l2dInfo = null; } // 元数据不留残（评审 Major-3）

  return { kind: 'live2d', load, tick, destroy, playRandomMotion, headTop, resize, get ready() { return !!model; } };
}
