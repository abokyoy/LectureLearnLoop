/**
 * 桌面陪学宠物（2026-11-28，方案 docs/superpowers/specs/2026-11-28-desktop-pet-design.md）
 *
 * 纯展示型 VRM 宠物：订阅小智语音引擎既有扇出（onEvent / windowOps.send），
 * 把「情绪→表情、逐句字幕→气泡、播放音量→口型」转给 pet://local 渲染页。
 * 不新增 ASR/TTS/LLM，不反向控制语音链路，零服务端改动。
 *
 * 纪律（对齐项目先例）：
 *  - 本文件顶层不 require electron（纯函数 node 直测，照 xz_socket.js 设计）；
 *    有状态部分经 createPetBridge(deps) 注入 electron 依赖后才有主进程行为。
 *  - pet:// 单 host：pet://local/<相对desktop路径> 发静态资源，
 *    pet://local/models/<id> 发 userData/pets 下的形象文件——同源免 CORS，
 *    模型字节走渲染层 fetch，绝不过 IPC（80MB 结构化克隆会卡死语音主线程）。
 *  - 一切配置写盘 .tmp+rename 原子替换，读失败回落默认（双开互踩防御）。
 *  - 逐帧音量事件**不落盘**（现有 xz_voice_events 旁路是 appendFileSync，勿仿）。
 */
'use strict';

const fs = require('fs');
const path = require('path');

/* ================================================================ 纯函数区 */

/**
 * 小智情绪词 → VRM 标准表情。输入是云端 llm.emotion 原样字符串，
 * 可能带 emoji 前缀 / 逗号多值 / 大小写混写，先清洗再按首个命中查表。
 * 返回 {name, w}；任何未识别输入回落 neutral，永不抛错。
 */
const EXPR_RULES = [
  // [表情名, 权重, 关键词集合]
  ['happy', 1.0, ['happy', 'delighted', 'laughing', 'funny', 'sweet', 'kind', 'loving', 'shy', 'playful', 'excited', 'proud', 'confident']],
  ['sad', 1.0, ['sad', 'cry', 'crying', 'whining', 'sadly', 'dejected', 'gloomy', 'lonely']],
  ['angry', 1.0, ['angry', 'annoyed', 'mad', 'disgusted', 'hate']],
  ['surprised', 1.0, ['surprised', 'shocked', 'amazed', 'astonished']],
  // awkward 系（尴尬/困惑）非规范表情名 → 弱化 surprised（评审 P1-3 口径）
  ['surprised', 0.5, ['embarrassed', 'flustered', 'quizzical', 'bewildered', 'confused', 'awkward']],
  ['relaxed', 1.0, ['thinking', 'thoughtful', 'bored', 'calm', 'relaxed', 'sleepy', 'cool', 'serene']],
];
const EXPR_INDEX = (() => {
  const m = Object.create(null);
  for (const [name, w, keys] of EXPR_RULES) for (const k of keys) m[k] = { name, w };
  return m;
})();

function emotionToExpr(raw) {
  if (typeof raw !== 'string') return { name: 'neutral', w: 0 };
  // 剥非字母（emoji/标点/数字）→ 小写整串；逗号/空格分词
  const words = raw.toLowerCase().replace(/[^a-z]+/g, ',').split(',').filter(Boolean);
  for (const wd of words) {
    const hit = EXPR_INDEX[wd];
    if (hit) return { name: hit.name, w: hit.w };
  }
  return { name: 'neutral', w: 0 };
}

/**
 * 形象文件魔数判定：'glb'（VRM1/GLB 容器，直载）| 'zip'（VRM0 常见 zip 封装，
 * 渲染层 fflate 解包取内层）| null（拒收）。输入前 4 字节。
 */
function modelKindOfHead(b0, b1, b2, b3) {
  if (b0 === 0x67 && b1 === 0x6c && b2 === 0x54 && b3 === 0x46) return 'glb'; // 'glTF'
  if (b0 === 0x50 && b1 === 0x4b && b2 === 0x03 && b3 === 0x04) return 'zip';  // 'PK\x03\x04'
  return null;
}

/** 原子写 JSON：先写 <file>.tmp 再 rename；失败抛给调用方处置 */
function safeWriteJsonSync(file, obj) {
  const tmp = file + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(obj, null, 2));
  fs.renameSync(tmp, file);
}

/** 读 JSON，任何异常（不存在/半截/类型错）回落 fallback，绝不炸启动 */
function readJsonSafeSync(file, fallback) {
  try {
    const o = JSON.parse(fs.readFileSync(file, 'utf8'));
    return (o && typeof o === 'object') ? o : fallback;
  } catch (e) { return fallback; }
}

/** id 消毒：只留 [A-Za-z0-9._-] 并拆散连续点（防 '..' 变体穿越），单个扩展名点保留 */
function sanitizeId(raw) {
  let s = String(raw || '').replace(/[^A-Za-z0-9._-]/g, '_');
  s = s.replace(/\.{2,}/g, '_').replace(/^\.+/, '');
  s = s.slice(0, 64);
  return s || 'model';
}

/** .moc3 魔数判定：'MOC3' = 4d 4f 43 33（Live2D 核心二进制容器） */
function isMoc3Head(b0, b1, b2, b3) {
  return b0 === 0x4d && b1 === 0x4f && b2 === 0x43 && b3 === 0x33;
}

/**
 * Live2D 入口校验（纯函数，node 直测）：settings 是解析后的 model3.json 对象，
 * hasRel(rel) 判断相对路径文件是否存在，headOf(rel) 取其前 4 字节。
 * 返回 '' = 合法；否则返回拒绝原因。只认 Cubism 3+（.moc3），拒老 2.x 的 .mtn 独活。
 */
function live2dEntryOk(settings, hasRel, headOf) {
  const fr = settings && settings.FileReferences;
  const moc = fr && fr.Moc;
  if (typeof moc !== 'string' || !moc) return 'model3.json 缺少 FileReferences.Moc';
  if (!/\.moc3$/i.test(moc)) return 'Moc 指向的不是 .moc3';
  if (!hasRel(moc)) return 'Moc 指向的文件不存在: ' + moc;
  const h = headOf(moc);
  if (!h || !isMoc3Head(h[0], h[1], h[2], h[3])) return '.moc3 魔数不对（非 MOC3 容器）';
  return '';
}

/** 递归目录体积（字节）；超 cap 早退返 null；目录不可读等 FS 错误返 -1（调用方区分提示语，评审 Major-4） */
function dirSizeLimited(dir, cap) {
  let total = 0;
  let oversize = false;
  const walk = (d) => {
    for (const ent of fs.readdirSync(d, { withFileTypes: true })) {
      const fp = path.join(d, ent.name);
      if (ent.isDirectory()) { walk(fp); }
      else if (ent.isFile()) {
        total += fs.statSync(fp).size;
        if (total > cap) { oversize = true; throw new Error('oversize'); }
      }
    }
  };
  try { walk(dir); } catch (e) { return oversize ? null : -1; }
  return total;
}

/** 在目录树里找第一个 *.model3.json（限深 4，zip 解包后常有单层套壳） */
function findModel3Json(dir, depth) {
  if (depth === undefined) depth = 4;
  if (depth <= 0) return null;
  let ents;
  try { ents = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return null; }
  for (const ent of ents) {
    if (ent.isFile() && /\.model3\.json$/i.test(ent.name)) return path.join(dir, ent.name);
  }
  for (const ent of ents) {
    if (ent.isDirectory()) {
      const hit = findModel3Json(path.join(dir, ent.name), depth - 1);
      if (hit) return hit;
    }
  }
  return null;
}

/* ============================================================ pet:// 协议 */

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json',
  '.vrm': 'application/octet-stream',
  '.glb': 'application/octet-stream',
  '.vrma': 'application/octet-stream',
  '.moc3': 'application/octet-stream',
  '.mtn3': 'application/octet-stream',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
};

/** 必须在 app.whenReady 之前调用 */
function registerScheme(protocol) {
  protocol.registerSchemesAsPrivileged([{
    scheme: 'pet',
    privileges: { standard: true, secure: true, supportFetchAPI: true, corsSupported: true, stream: true },
  }]);
}

/** ready 之后挂载路由；opts: {protocol, net, rootDir, petsDir, log} */
function mountProtocol(opts) {
  const { protocol, net, rootDir, petsDir, log } = opts;
  protocol.handle('pet', async (req) => {
    try {
      const u = new URL(req.url);
      if (u.hostname !== 'local') return resp404('host');
      let p = decodeURIComponent(u.pathname);
      if (p.indexOf('..') !== -1) return resp404('traversal');
      let file;
      if (p.startsWith('/models/')) {
        // Live2D 形象是目录（id/ textures/ motions/ 子层级）：逐段消毒、限深 4，
        // '..' 已在上方全局拦截；单段旧行为（models/xxx.vrm）完全兼容
        const segs = p.slice('/models/'.length).split('/').filter(Boolean);
        if (!segs.length || segs.length > 4) return resp404('depth');
        file = path.join(petsDir, ...segs.map((s) => sanitizeId(s)));
      } else {
        file = path.join(rootDir, p.replace(/^\//, ''));
        // 静态白名单：只开 pet 相关入口与 vendor 子树，别把整个 desktop 目录裸出去
        const rp = path.resolve(file), rr = path.resolve(rootDir);
        const okBase = rp === rr ? false : rp.startsWith(rr + path.sep);
        const allowed = okBase && (/^[/\\]pet(_[^/\\]*)?\.(html|js|css|mjs)$/.test(p) || p.startsWith('/pet_vendor/') || p.startsWith('/pet_assets/vrma/'));
        if (!allowed) return resp404('scope');
      }
      if (!fs.existsSync(file) || !fs.statSync(file).isFile()) return resp404('miss');
      const r = await net.fetch('file:///' + file.replace(/\\/g, '/'));
      const type = MIME[path.extname(file).toLowerCase()] || 'application/octet-stream';
      return new Response(r.body, { status: 200, headers: { 'Content-Type': type } });
    } catch (e) {
      if (log) { try { log('protocol', String((e && e.message) || e)); } catch (e2) {} }
      return resp404('err');
    }
  });
  function resp404(why) { return new Response('pet404:' + why, { status: 404 }); }
}

/* ============================================================ 宠物桥主体 */

const PET_W = 260, PET_H = 300;
const DOCK_MARGIN = 10;      // 停靠位距主窗右下角内边距
const UNDOCK_PX = 80;        // 拖出判定阈值（CSS 原生拖，无逐帧 IPC，无拖影）
const MODEL_MAX_BYTES = 80 * 1024 * 1024;
const DIR_MAX_BYTES = 150 * 1024 * 1024; // Live2D 整目录/zip 上限（贴图+动作比单文件宽）

function createPetBridge(deps) {
  return new PetBridge(deps);
}

class PetBridge {
  /**
   * deps: { electron:{app, ipcMain, dialog, screen}, getMainWindow(), frameRms(),
   *         configDir, rootDir, log? , testMode? }
   */
  constructor(deps) {
    this.d = deps;
    this.e = deps.electron;
    this.win = null;
    this.mode = 'dock';
    this._undocking = false;       // 自家 setPosition 与 move 事件回环断开旗标
    this._suppressMoveUntil = 0;   // dock/undock 后 move 异步重排的时间窗抑制（评审 Minor-7）
    this._dragPend = null;         // 自绘拖动待应用增量（主进程侧限频）
    this._dragTimer = 0;
    this.scale = 1;                // 拖把手缩放倍率 1~2.5（2026-11-29 用户要求，持久化）
    this._petW = PET_W; this._petH = PET_H; // 当前真实窗体尺寸（锚点/钳位都按它算）
    this._rzTimer = 0;
    this._lessonOn = false; // 当前课堂连接态（引擎 sessionActive 映射，宠物窗重建补推用）
    this._geomTimer = 0;
    this._levelLast = 0;
    this.petsDir = path.join(deps.configDir, 'pets');
    this.cfgFile = path.join(deps.configDir, 'pet_config.json');
    this.geomFile = path.join(deps.configDir, 'pet_geom.json');
    this.logFile = path.join(deps.configDir, 'pet_debug.log');
    this.cfg = readJsonSafeSync(this.cfgFile, { active: '', enabled: true });
    this._registerIpc();
  }

  log(what, detail) {
    // 状态级日志（加载/切换/导入/降级），逐帧音量绝不进来
    try {
      fs.appendFileSync(this.logFile, JSON.stringify({ ts: new Date().toISOString(), what, detail: String(detail == null ? '' : detail).slice(0, 300) }) + '\n');
    } catch (e) { /* 日志失败不断链 */ }
  }

  /* ------------------------------------------------ 形象库（vrm 单文件 + live2d 目录双形态） */
  ensurePetsDir() {
    try {
      if (!fs.existsSync(this.petsDir)) fs.mkdirSync(this.petsDir, { recursive: true });
      let lib = this._scanLibrary();
      if (!lib.length) {
        // 首启复制内置形象（.part+rename，双进程并发复制不产生半截文件）
        const src = path.join(this.d.rootDir, 'pet_assets', 'pet_default.vrm');
        const dst = path.join(this.petsDir, 'pet_default.vrm');
        if (fs.existsSync(src) && !(fs.existsSync(dst) && fs.statSync(dst).size > 0)) {
          const part = dst + '.part';
          fs.copyFileSync(src, part);
          fs.renameSync(part, dst);
        }
        lib = this._scanLibrary(); // 复制后重扫：首启active必须看得见刚入库的内置形象（E2E根因修复）
      }
      const ids = lib.map((m) => m.id);
      if (!this.cfg.active || ids.indexOf(this.cfg.active) === -1) {
        this.cfg.active = ids[0] || '';
        try { safeWriteJsonSync(this.cfgFile, this.cfg); } catch (e) {}
      }
      return true;
    } catch (e) { this.log('petsDirFail', e && e.message); return false; }
  }

  _scanLibrary() {
    const items = [];
    try {
      for (const f of fs.readdirSync(this.petsDir)) {
        if (f.startsWith('.')) continue; // 导入临时目录等隐藏项一律不进库
        const fp = path.join(this.petsDir, f);
        let st;
        try { st = fs.statSync(fp); } catch (e) { continue; }
        if (st.isFile() && /\.(vrm|glb)$/i.test(f)) items.push({ id: f, kind: 'vrm' });
        else if (st.isDirectory()) {
          const entry = this._live2dEntry(fp);
          if (entry) items.push({ id: f, kind: 'live2d', entry });
        }
      }
    } catch (e) { return items; }
    items.sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    return items;
  }

  /** 目录里第一个能通过入口校验的 *.model3.json 文件名；不是合法 Live2D 根则空串 */
  _live2dEntry(dir) {
    try {
      const names = fs.readdirSync(dir).filter((x) => /\.model3\.json$/i.test(x));
      for (const name of names) {
        const settings = readJsonSafeSync(path.join(dir, name), null);
        if (!settings) continue;
        const rel2abs = (rel) => path.join(dir, String(rel).replace(/\//g, path.sep));
        const bad = live2dEntryOk(settings,
          (rel) => { try { return fs.existsSync(rel2abs(rel)) && fs.statSync(rel2abs(rel)).isFile(); } catch (e) { return false; } },
          (rel) => { try { const fd = fs.openSync(rel2abs(rel), 'r'); const h = Buffer.alloc(4); fs.readSync(fd, h, 0, 4, 0); fs.closeSync(fd); return h; } catch (e) { return null; } });
        if (!bad) return name;
      }
    } catch (e) {}
    return '';
  }

  /** id → pet:// 地址（live2d 指到目录内 model3.json，vrm 指到文件） */
  _modelUrl(id) {
    const hit = this._scanLibrary().find((m) => m.id === id);
    if (!hit) return '';
    return hit.kind === 'live2d'
      ? 'pet://local/models/' + hit.id + '/' + hit.entry
      : 'pet://local/models/' + hit.id;
  }

  /* ------------------------------------------------ 窗口生命周期 */
  /** force=true：设置页手动唤出不受开机自启开关（cfg.enabled）限制 */
  start(force) {
    if (this.cfg.enabled === false && !force) { this.log('start', 'disabled-by-config'); return; }
    // GPU 状态只记录不拦截（2026-11-28 E2E 修正）：软件合成会话（RDP/无独显）下
    // Chromium 仍有 SwiftShader 软 WebGL，能渲染小窗 VRM；真正不可用时由渲染层
    // 自检 WebGL 上下文失败后自行关窗，不会留下黑块。
    try {
      const g = this.e.app.getGPUFeatureStatus ? this.e.app.getGPUFeatureStatus() : {};
      this.log('gpuStatus', JSON.stringify(g).slice(0, 280));
    } catch (e) { /* 判据取不到不影响创建 */ }
    if (!this.ensurePetsDir()) return;
    const { BrowserWindow } = this.e;
    const main = this.d.getMainWindow();
    const geom = readJsonSafeSync(this.geomFile, null);
    const opts = {
      width: PET_W, height: PET_H,
      frame: false, transparent: true, backgroundColor: '#00000000',
      skipTaskbar: true, resizable: false, hasShadow: false,
      show: false, fullscreenable: false, maximizable: false, minimizable: false,
      webPreferences: {
        preload: path.join(this.d.rootDir, 'preload.js'),
        contextIsolation: true, nodeIntegration: false,
        backgroundThrottling: false, // 同悬浮窗口径：RAF 驱动待机动画不可被节流停摆
      },
    };
    // 恢复上次缩放（2026-11-29 拖把手放大）：等比钳 1~2.5x，锚点/钳位改用真实尺寸
    const s0 = geom && Number.isFinite(geom.scale) ? Math.max(1, Math.min(2.5, geom.scale)) : 1;
    this.scale = s0;
    opts.width = this._petW = Math.round(PET_W * s0);
    opts.height = this._petH = Math.round(PET_H * s0);
    if (geom && geom.mode === 'float' && Number.isFinite(geom.x) && Number.isFinite(geom.y)) {
      // 换屏/拔屏后旧坐标可能在屏外（评审 Minor-6）：不在任一显示器内的 float 位直接回落停靠
      if (this._onAnyScreen(geom.x, geom.y)) {
        opts.x = geom.x; opts.y = geom.y;
        this.mode = 'float';
      } else {
        this.mode = 'dock';
        if (main && !main.isDestroyed()) opts.parent = main;
        Object.assign(opts, this._dockPos());
      }
    } else {
      this.mode = 'dock';
      if (main && !main.isDestroyed()) opts.parent = main;
      Object.assign(opts, this._dockPos());
    }
    this.win = new BrowserWindow(opts);
    if (this.mode === 'float') this.win.setAlwaysOnTop(true, 'screen-saver');
    this.win.loadURL('pet://local/pet.html');
    this.win.once('ready-to-show', () => { if (this.win && !this.win.isDestroyed()) this.win.showInactive(); });
    this.win.webContents.once('did-finish-load', () => this._pushInit());
    this.win.on('move', () => this._onMove());
    this.win.on('closed', () => { this.win = null; });
    this.log('windowOpen', this.mode);
  }

  _dockPos() {
    const W = this._petW || PET_W, H = this._petH || PET_H;
    const main = this.d.getMainWindow();
    if (!main || main.isDestroyed()) {
      const wa = this.e.screen.getPrimaryDisplay().workArea;
      return { x: wa.x + wa.width - W - 40, y: wa.y + wa.height - H - 40 };
    }
    const b = main.getContentBounds();
    return { x: b.x + b.width - W - DOCK_MARGIN, y: b.y + b.height - H - DOCK_MARGIN };
  }

  /** 坐标点（窗口左上角）是否落在任一显示器范围内（启动时屏校验用） */
  _onAnyScreen(x, y) {
    const W = this._petW || PET_W, H = this._petH || PET_H; // 实际窗宽参与容差（评审 Minor-4）
    try {
      return this.e.screen.getAllDisplays().some((d) => {
        const wa = d.workArea;
        return x >= wa.x - W && x <= wa.x + wa.width && y >= wa.y - H && y <= wa.y + wa.height;
      });
    } catch (e) { return true; } // 取不到屏信息时不误杀旧配置
  }

  /** 所有显示器工作区的并集矩形（跨屏拖拽允许越出单屏，评审 Major-1） */
  _screenUnion() {
    const W = this._petW || PET_W, H = this._petH || PET_H;
    const ds = this.e.screen.getAllDisplays();
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const d of ds) {
      const wa = d.workArea;
      minX = Math.min(minX, wa.x); minY = Math.min(minY, wa.y);
      maxX = Math.max(maxX, wa.x + wa.width); maxY = Math.max(maxY, wa.y + wa.height);
    }
    return { minX, minY, maxX: maxX - W, maxY: maxY - H };
  }

  dock() {
    if (!this.win || this.win.isDestroyed()) return;
    const main = this.d.getMainWindow();
    this.mode = 'dock';
    this._undocking = true;
    this._suppressMoveUntil = Date.now() + 400; // move 事件异步派发，同步旗标拦不住（评审 Minor-7）：时间窗抑制
    try { this.win.setAlwaysOnTop(false); } catch (e) {}
    try { if (main && !main.isDestroyed()) this.win.setParentWindow(main); } catch (e) {}
    const p = this._dockPos();
    this.win.setPosition(p.x, p.y);
    this._saveGeom({ mode: 'dock' });
    this._undocking = false;
    this._send({ kind: 'mode', mode: 'dock' });
    this.log('dock', 'ok');
  }

  undock() {
    if (!this.win || this.win.isDestroyed()) return;
    this.mode = 'float';
    this._undocking = true;
    this._suppressMoveUntil = Date.now() + 400;
    try { this.win.setParentWindow(null); } catch (e) {}
    try { this.win.setAlwaysOnTop(true, 'screen-saver'); } catch (e) {}
    this._undocking = false;
    // 立即落盘悬浮态（评审 Minor-5）：不然切悬浮后未再移动就退出，下次启动回到停靠
    const p = this.win.getPosition();
    this._saveGeom({ mode: 'float', x: p[0], y: p[1] });
    this._send({ kind: 'mode', mode: 'float' });
    this.log('undock', 'float');
  }

  _onMove() {
    if (!this.win || this.win.isDestroyed() || this._undocking) return;
    if (Date.now() < (this._suppressMoveUntil || 0)) return; // 自家 dock/undock 引发的重排不回灌判定
    if (this.mode === 'dock') {
      // 主窗最小化/隐藏时 getContentBounds 返哨兵值(-32000)，会被误判「被拖离」
      // 而自发转悬浮浮在桌面（评审 Minor-8）：此时不做拖离判定
      const main = this.d.getMainWindow();
      if (!main || main.isDestroyed() || main.isMinimized() || !main.isVisible()) return;
      // 用户把停靠的宠物拖离锚点足够远 → 转自由悬浮（owned 窗可独立拖动）
      const p = this.win.getPosition();
      const a = this._dockPos();
      if (Math.abs(p[0] - a.x) + Math.abs(p[1] - a.y) > UNDOCK_PX) this.undock();
      return;
    }
    // 悬浮模式：节流 500ms 落位（move 风暴里只在停手后写一次）
    if (this._geomTimer) clearTimeout(this._geomTimer);
    this._geomTimer = setTimeout(() => {
      this._geomTimer = 0;
      if (this.win && !this.win.isDestroyed()) {
        const p = this.win.getPosition();
        this._saveGeom({ mode: 'float', x: p[0], y: p[1] });
      }
    }, 500);
  }

  /** 自绘拖动：按增量移动窗体。钳位用全部显示器并集（单屏钳会把宠物焊死在第一块屏，
      评审 Major-1）；主进程侧再限频 ≤40Hz 且不丢增量（评审 Minor-9：前端节流不可信） */
  _dragBy(dx, dy) {
    if (!this.win || this.win.isDestroyed()) return;
    if (!dx && !dy) return;
    const pend = this._dragPend = this._dragPend || { dx: 0, dy: 0 };
    pend.dx += dx; pend.dy += dy;
    if (this._dragTimer) return; // 限频窗口内：只累积，尾随定时器统一应用
    this._dragApply();
  }

  _dragApply() {
    const p0 = this._dragPend; this._dragPend = null;
    if (p0 && this.win && !this.win.isDestroyed()) {
      const [cx, cy] = this.win.getPosition();
      let nx = cx + p0.dx, ny = cy + p0.dy;
      try {
        const u = this._screenUnion();
        nx = Math.max(u.minX, Math.min(u.maxX, nx));
        ny = Math.max(u.minY, Math.min(u.maxY, ny));
      } catch (e) { /* 取屏信息异常时不钳，直接移动 */ }
      try { this.win.setPosition(Math.round(nx), Math.round(ny)); } catch (e) {}
    }
    this._dragTimer = setTimeout(() => {
      this._dragTimer = 0;
      if (this._dragPend) this._dragApply();
    }, 25);
  }

  /** 拖把手缩放：等比（260:300）只取倍率，钳 1~2.5x；setContentSize 不改位置，
      窗口往右下长——主窗锚点用真实尺寸计算故停靠不跑位；落盘节流只在停手后写一次 */
  _resizePet(w, h) {
    if (!this.win || this.win.isDestroyed()) return;
    if (!w || !h) return;
    const s = Math.max(1, Math.min(2.5, Math.max(w / PET_W, h / PET_H)));
    const fw = Math.round(PET_W * s), fh = Math.round(PET_H * s);
    if (fw === this._petW && fh === this._petH) return;
    this._petW = fw; this._petH = fh; this.scale = s;
    try { this.win.setContentSize(fw, fh); } catch (e) {}
    // 停靠态缩放后立即重锚（评审 Major-2）：setContentSize 往右下长，旧左上角
    // 与新锚点偏差会超过拖离阈值→主窗一动就被误判「被拖离」自发转悬浮
    if (this.mode === 'dock') {
      this._suppressMoveUntil = Date.now() + 600;
      const p = this._dockPos();
      try { this.win.setPosition(p.x, p.y); } catch (e) {}
    }
    if (this._rzTimer) clearTimeout(this._rzTimer);
    this._rzTimer = setTimeout(() => {
      this._rzTimer = 0;
      if (!this.win || this.win.isDestroyed()) return;
      // 按当前 mode 写全字段：只传 {mode} 会把 float 的 x/y 抹掉（重启丢位置）
      if (this.mode === 'float') {
        const p = this.win.getPosition();
        this._saveGeom({ mode: 'float', x: p[0], y: p[1] });
      } else {
        this._saveGeom({ mode: 'dock' });
      }
    }, 500);
  }

  _saveGeom(g) {
    // scale 独立于 mode/x/y 持久化：所有调用方自动携带当前缩放
    try { safeWriteJsonSync(this.geomFile, Object.assign({ scale: this.scale || 1 }, g)); } catch (e) {}
  }

  onMainWindowClosed() { this.destroy(); }

  /* ------------------------------------------------ 设置页面板控制（2026-11-28）
     仅供 main.js 的 pet:ctl 通道调用（那条通道已闸死 sender=主窗）；
     宠物窗自己的 llPet 桥仍走 _isPetSender 旧闸，两套入口互不绕过。 */
  state() {
    return {
      open: !!(this.win && !this.win.isDestroyed()),
      mode: this.mode,
      enabled: this.cfg.enabled !== false,
    };
  }

  control(op, arg) {
    if (op === 'status') return Object.assign({ ok: true }, this.state());
    if (op === 'show') {
      if (!this.win || this.win.isDestroyed()) this.start(true);
      this.log('ctl', 'show');
    } else if (op === 'hide') {
      this.destroy();
      this.log('ctl', 'hide');
    } else if (op === 'mode') {
      if (arg === 'dock') this.dock(); else if (arg === 'float') this.undock();
    } else if (op === 'boot') {
      this.cfg.enabled = !!arg;
      try { safeWriteJsonSync(this.cfgFile, this.cfg); } catch (e) { return { ok: false, error: '配置写入失败' }; }
      this.log('boot', this.cfg.enabled ? 'on' : 'off');
    } else {
      return { ok: false, error: '未知操作' };
    }
    return Object.assign({ ok: true }, this.state());
  }

  destroy() {
    if (this.win && !this.win.isDestroyed()) { try { this.win.destroy(); } catch (e) {} }
    this.win = null;
  }

  /* ------------------------------------------------ 渲染层通信 */
  _isPetSender(sender) {
    try { return !!(this.win && !this.win.isDestroyed() && sender === this.win.webContents); }
    catch (e) { return false; }
  }

  _send(payload) {
    if (!this.win || this.win.isDestroyed()) return;
    try { this.win.webContents.send('pet:evt', payload); } catch (e) {}
  }

  _pushInit() {
    if (!this.win || this.win.isDestroyed()) return;
    try {
      this.win.webContents.send('pet:init', {
        model: this._modelUrl(this.cfg.active),
        mode: this.mode,
        models: this._scanLibrary(),
      });
      // 十一轮补（评审 m1）：宠物窗重建后补推当前课堂态，防渲染层卡在旧 lesson 值
      if (this._lessonOn) this._send({ kind: 'lesson', on: true });
    } catch (e) { this.log('pushInitFail', e && e.message); }
  }

  /* --------------------------------- 引擎旁路（main.js 注入调用） */
  onEngineEvent(evt) {
    if (!evt) return;
    // 十一轮复审(e)：课堂态跟踪必须在窗口闸之前——宠物窗关闭期间开课，
    // _lessonOn 停在旧值会让重新唤出后补推错报 false，整堂课近镜头永不生效
    if (evt.type === 'state') this._lessonOn = !!(evt.state && evt.state.sessionActive);
    if (!this.win || this.win.isDestroyed()) return;
    try {
      if (evt.type === 'emotion') {
        const e = emotionToExpr(evt.emotion);
        this._send({ kind: 'expr', name: e.name, w: e.w, raw: String(evt.emotion || '').slice(0, 40) });
      } else if (evt.type === 'tts' && evt.state === 'sentence') {
        const t = String(evt.text || '');
        if (t) this._send({ kind: 'bubble', text: t.slice(0, 120) });
      } else if (evt.type === 'tts' && evt.state === 'stop') {
        this._send({ kind: 'silence' });
      } else if (evt.type === 'barge') {
        // 老师被打断时云端没有 tts stop（评审 P2-1）：主动闭嘴收气泡
        this._send({ kind: 'barge' });
      } else if (evt.type === 'state') {
        // 十一轮评审 C1：引擎状态载荷里根本没有 connected 字段，生产判「上课中」
        // 统一用 sessionActive（!!session）——读错字段会让近镜头常驻永不生效
        this._send({ kind: 'lesson', on: this._lessonOn });
      } else if (evt.type === 'level' && this.d.testMode) {
        // 仅测试模式：模拟 play 通道音量，验证口型 attack/release 链路
        this._send({ kind: 'level', v: Math.max(0, Math.min(1, Number(evt.v) || 0)) });
      } else if (evt.type === 'cursor' && this.d.testMode) {
        // 仅测试模式：借主进程（用户桌面会话）移真实光标/读光标位。
        // Agent 终端与用户桌面不同会话，SetCursorPos 在终端里静默失效；主进程 spawn
        // 的 powershell 与用户同桌面，才能做「OS 命中穿透修复」的真实验证（T10）。
        try {
          const cps = require('child_process');
          const ps1 = path.join(this.d.rootDir, 'test_mouse_move.ps1');
          if (evt.get) {
            const r = cps.execSync('powershell -ExecutionPolicy Bypass -File "' + ps1 + '" -Get', { encoding: 'utf8' }).trim();
            this._send({ kind: 'cursorPos', pos: r });
          } else {
            cps.spawn('powershell', ['-ExecutionPolicy', 'Bypass', '-File', ps1, '-X', String(evt.x | 0), '-Y', String(evt.y | 0)], { stdio: 'ignore' });
          }
        } catch (e) { /* 测试旁路不炸主链 */ }
      } else if (evt.type === 'testEvt' && this.d.testMode) {
        // 十二轮专项：直通渲染层 kind 消息（新小动作/指定 VRMA 片段的断言链路）；
        // test-inject 双闸（LL_PET_TEST=1 + sender=宠物窗）+ testMode 三重保护，生产收不到
        // 评审 N1：再加 kind 白名单（纵深防御）——只放开断言用的两类，其余 kind 走原事件
        const inner = evt.evt || {};
        if (inner.kind === 'gesture' || inner.kind === 'clip') this._send(inner);
      }
    } catch (e) { /* 宠物旁路绝不影响语音主链 */ }
  }

  /** windowOps.send 旁路：只吃 play/hold/flush 三个通道，其余忽略 */
  onWindowMsg(ch, payload) {
    if (!this.win || this.win.isDestroyed()) return;
    try {
      if (ch === 'play' && payload && payload.pcm) {
        const i16 = new Int16Array(payload.pcm.buffer, payload.pcm.byteOffset, Math.floor(payload.pcm.byteLength / 2));
        const rms = this.d.frameRms(i16) / 32767;
        const now = Date.now();
        if (now - this._levelLast < 33) return;   // ≤30Hz 节流，够口型用
        this._levelLast = now;
        this._send({ kind: 'level', v: Math.min(1, rms * 2.2) });
      } else if (ch === 'hold' || ch === 'flush') {
        this._send({ kind: 'silence' });
      }
    } catch (e) { /* 同上，不抛出 */ }
  }

  /* ------------------------------------------------ IPC（sender 全闸） */
  _registerIpc() {
    const { ipcMain } = this.e;
    const guard = (fn) => (e, ...a) => {
      if (!this._isPetSender(e.sender)) return null;      // preload 全窗共享，远程页一律拒绝
      return fn(e, ...a);
    };
    ipcMain.handle('pet:list', guard(() => ({ models: this._scanLibrary(), active: this.cfg.active })));
    // 页就绪反向握手：渲染层订阅完 onInit/onEvt 才调用，init 绝不丢（比 did-finish-load 可靠）
    ipcMain.handle('pet:booted', guard(() => { this._pushInit(); return { ok: true }; }));
    ipcMain.handle('pet:modelUrl', guard((_e, id) => this._modelUrl(sanitizeId(id))));
    ipcMain.handle('pet:activate', guard((_e, id) => {
      const sid = sanitizeId(id);
      if (this._scanLibrary().map((m) => m.id).indexOf(sid) === -1) return { ok: false, error: '形象不存在' };
      this.cfg.active = sid;
      try { safeWriteJsonSync(this.cfgFile, this.cfg); } catch (e) { return { ok: false, error: '配置写入失败' }; }
      this._send({ kind: 'switch', url: this._modelUrl(sid) });
      this.log('activate', sid);
      return { ok: true };
    }));
    ipcMain.handle('pet:import', guard(async () => {
      try {
        const r = await this.e.dialog.showOpenDialog(this.win, {
          title: '导入卡通形象（.vrm / .glb / Live2D：.model3.json / .zip）',
          filters: [{ name: '形象文件', extensions: ['vrm', 'glb', 'zip', 'json'] }],
          properties: ['openFile'],
        });
        if (r.canceled || !r.filePaths.length) return { ok: false, canceled: true };
        const src = r.filePaths[0];
        const name = path.basename(src);
        const ext = path.extname(name).toLowerCase();
        const base = sanitizeId(name.replace(/\.model3\.json$/i, '').replace(/\.[^.]+$/i, ''));
        let id = '';      // 库内形象 id（live2d=目录名，vrm=文件名）
        let entry = '';   // live2d 的 model3.json 文件名
        if (ext === '.json') {
          // Live2D：选中 .model3.json 后整目录拷贝（moc3/贴图/动作是兄弟文件）
          if (!/\.model3\.json$/i.test(name)) return { ok: false, error: '这个 .json 不是 .model3.json' };
          const srcDir = path.dirname(src);
          const sz = dirSizeLimited(srcDir, DIR_MAX_BYTES);
          if (sz === -1) return { ok: false, error: '模型目录读不了（权限/占用）' };
          if (sz === null) return { ok: false, error: '模型目录过大（上限 150MB）' };
          id = base || sanitizeId(path.basename(srcDir));
          let n = 1;
          while (fs.existsSync(path.join(this.petsDir, id))) id = (base || 'model') + '-' + (++n);
          const dst = path.join(this.petsDir, id);
          // 拷贝半截失败（磁盘满/权限）不留半成品目录（评审 Major-1）
          try { fs.cpSync(srcDir, dst, { recursive: true }); }
          catch (e) { try { fs.rmSync(dst, { recursive: true, force: true }); } catch (e2) {} throw e; }
          entry = sanitizeId(name);
          if (!this._live2dEntry(dst)) {
            try { fs.rmSync(dst, { recursive: true, force: true }); } catch (e) {}
            return { ok: false, error: '这个 model3.json 找不到有效的 .moc3' };
          }
        } else if (ext === '.zip') {
          // Live2D zip 包：系统 tar.exe（Win10+ bsdtar）解出，剥单层套壳后入库
          const st = fs.statSync(src);
          if (!st.isFile() || st.size > DIR_MAX_BYTES) return { ok: false, error: '文件过大或不可读（上限 150MB）' };
          const cps = require('child_process');
          const tmp = path.join(this.petsDir, '.import-' + Date.now().toString(36));
          fs.mkdirSync(tmp, { recursive: true });
          let code = -2;
          try { code = cps.spawnSync('tar.exe', ['-xf', src, '-C', tmp], { windowsHide: true, timeout: 60000 }).status; } catch (e) { code = -2; }
          const m3 = findModel3Json(tmp, 4);
          if (code !== 0 || !m3) {
            try { fs.rmSync(tmp, { recursive: true, force: true }); } catch (e) {}
            return { ok: false, error: code !== 0 ? 'zip 解压失败' : 'zip 里没有 .model3.json（不是 Live2D 模型；VRM0 的 zip 请选 .vrm 文件）' };
          }
          const modelRoot = path.dirname(m3);
          entry = sanitizeId(path.basename(m3));
          id = base || sanitizeId(path.basename(modelRoot));
          let n = 1;
          while (fs.existsSync(path.join(this.petsDir, id))) id = (base || 'model') + '-' + (++n);
          const dst = path.join(this.petsDir, id);
          try { fs.cpSync(modelRoot, dst, { recursive: true }); }
          catch (e) { try { fs.rmSync(dst, { recursive: true, force: true }); } catch (e2) {} throw e; }
          finally { try { fs.rmSync(tmp, { recursive: true, force: true }); } catch (e) {} }
          if (!this._live2dEntry(dst)) {
            try { fs.rmSync(dst, { recursive: true, force: true }); } catch (e) {}
            return { ok: false, error: 'zip 内 model3.json 指向的 .moc3 校验失败' };
          }
        } else {
          // VRM/GLB 单文件（VRM0 的 zip 容器扩展名应为 .vrm，解包在渲染层）
          const st = fs.statSync(src);
          if (!st.isFile() || st.size > MODEL_MAX_BYTES) return { ok: false, error: '文件过大或不可读（上限 80MB）' };
          const fd = fs.openSync(src, 'r');
          const head = Buffer.alloc(4);
          fs.readSync(fd, head, 0, 4, 0);
          fs.closeSync(fd);
          if (!modelKindOfHead(head[0], head[1], head[2], head[3])) {
            return { ok: false, error: '这个文件不是形象（VRM：GLB/zip 容器；Live2D：请选 .model3.json 或 .zip）' };
          }
          id = base + '.vrm';
          let n = 1;
          while (fs.existsSync(path.join(this.petsDir, id))) { id = base + '-' + (++n) + '.vrm'; }
          const dst = path.join(this.petsDir, id);
          const part = dst + '.part';
          fs.copyFileSync(src, part);
          fs.renameSync(part, dst);
        }
        this.cfg.active = id;
        try { safeWriteJsonSync(this.cfgFile, this.cfg); } catch (e) {}
        const url = 'pet://local/models/' + id + (entry ? '/' + entry : '');
        this._send({ kind: 'switch', url });
        this.log('import', id + ' <- ' + src);
        return { ok: true, id, url, models: this._scanLibrary() };
      } catch (e) {
        this.log('importFail', e && e.message);
        return { ok: false, error: String((e && e.message) || e).slice(0, 120) };
      }
    }));
    ipcMain.handle('pet:mode', guard((_e, m) => {
      if (m === 'dock') this.dock(); else if (m === 'float') this.undock();
      return { ok: true, mode: this.mode };
    }));
    // 自绘拖动（2026-11-28 用户实报：native drag 区吞掉 hover/右键菜单）：
    // 渲染层 rAF 合帧后上报屏幕坐标增量，此处钳屏移动。故意不设 _undocking：
    // 要让它触发 move 事件走 _onMove（停靠被拖离锚点>80px→自动转悬浮、落位持久化）。
    ipcMain.on('pet:drag-move', (e, dx, dy) => {
      if (!this._isPetSender(e.sender)) return;
      this._dragBy(Number(dx) || 0, Number(dy) || 0);
    });
    // 拖把手缩放（2026-11-29 用户要求）：渲染层发目标宽高，此处等比钳位 1~2.5x 后应用
    ipcMain.on('pet:resize', (e, w, h) => {
      if (!this._isPetSender(e.sender)) return;
      this._resizePet(Number(w) || 0, Number(h) || 0);
    });
    ipcMain.handle('pet:close', guard(() => {
      this.destroy();     // 本次会话关闭；下次启动仍按配置出现（开机自启另有开关）
      this.log('close', 'session');
      return { ok: true };
    }));
    ipcMain.handle('pet:boot', guard((_e, on) => {
      this.cfg.enabled = !!on;
      try { safeWriteJsonSync(this.cfgFile, this.cfg); } catch (e) {}
      this.log('boot', this.cfg.enabled ? 'on' : 'off');
      return { ok: true };
    }));
    // 测试注入钩子：仅 LL_PET_TEST=1 且 sender=宠物窗 双闸（preload 是全窗共享的）
    ipcMain.handle('pet:test-inject', guard((_e, evt) => {
      if (!this.d.testMode) return { ok: false, error: 'test off' };
      this.onEngineEvent(evt);
      return { ok: true };
    }));
  }
}

module.exports = {
  emotionToExpr, modelKindOfHead, safeWriteJsonSync, readJsonSafeSync, sanitizeId,
  isMoc3Head, live2dEntryOk, dirSizeLimited, findModel3Json,
  registerScheme, mountProtocol, createPetBridge,
  PET_W, PET_H, EXPR_RULES,
};
