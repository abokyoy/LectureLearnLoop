/**
 * 预加载脚本：向渲染进程暴露最小安全接口。
 * - llShell: 基础信息
 * - llAsr:   流式语音识别（PCM 帧上行 + 字幕事件下行，WS 在主进程）
 * - llCapture: 屏幕取帧 + 框选截屏窗口
 */
const { contextBridge, ipcRenderer } = require('electron');

// 登录态跨窗口同步：未勾选“记住登录”时 token 只存在于主窗口 sessionStorage（子窗口不共享），
// 由主进程 auth:getToken 按需拉取主窗口实时 token 缓存在此；页面 token() 读缓存，
// 关键操作前 await llAuth.refresh() 取最新值（overlay.html / note_picker.html）。
let __llAuthToken = '';
contextBridge.exposeInMainWorld('llAuth', {
  getToken: () => __llAuthToken,
  refresh: async () => {
    try { __llAuthToken = (await ipcRenderer.invoke('auth:getToken')) || ''; } catch (e) { /* 保留当前缓存 */ }
    return __llAuthToken;
  },
});

contextBridge.exposeInMainWorld('llShell', {
  getServerBase: () => ipcRenderer.invoke('app:getServerBase'),
  openOverlay: () => ipcRenderer.invoke('overlay:open'),
});

contextBridge.exposeInMainWorld('llAsr', {
  /** 开启会话：cfg 来自 /api/asr/config 的 data */
  start: (cfg) => ipcRenderer.invoke('asr:start', cfg),
  /** 上行一帧 16k Int16LE PCM（ArrayBuffer） */
  sendChunk: (arrayBuffer) => ipcRenderer.send('asr:chunk', arrayBuffer),
  stop: () => ipcRenderer.invoke('asr:stop'),
  /** 订阅字幕事件：cb({type:'open'|'interim'|'final'|'error'|'close', text}) */
  onResult: (cb) => {
    const listener = (_e, ev) => cb(ev);
    ipcRenderer.on('asr:result', listener);
    return () => ipcRenderer.removeListener('asr:result', listener);
  },
});

contextBridge.exposeInMainWorld('llCapture', {
  /** 抓取全屏，返回 {dataUrl, width, height}（物理像素） */
  getScreen: () => ipcRenderer.invoke('capture:getScreen'),
  /** 打开框选窗口，用户选完后 resolve {x,y,width,height}（CSS 像素）或 null */
  selectRegion: () => ipcRenderer.invoke('capture:selectRegion'),
  /** 直接截取整个屏幕 */
  fullScreen: () => ipcRenderer.invoke('capture:fullScreen'),
});

// 悬浮窗拖拽已改 CSS app-region 原生拖（不再需要逐帧 IPC）；收起 / 关闭均销毁主进程窗口，避免黑浮层残留
// llOverlayResize：右下角把手拖拽改尺寸（目标宽高由页面计算，主进程钳范）
contextBridge.exposeInMainWorld('llOverlayResize', (w, h) => ipcRenderer.send('overlay:resize', w, h));
contextBridge.exposeInMainWorld('overlayMin', () => ipcRenderer.invoke('overlay:close'));
contextBridge.exposeInMainWorld('overlayClose', () => ipcRenderer.invoke('overlay:close'));

// 框选窗口专用（capture.html）
contextBridge.exposeInMainWorld('llCaptureSel', {
  onImage: (cb) => {
    const l = (_e, s) => cb(s);
    ipcRenderer.on('capture:image', l);
    return () => ipcRenderer.removeListener('capture:image', l);
  },
  submit: (rect) => ipcRenderer.send('capture:region-selected', rect),
  cancel: () => ipcRenderer.send('capture:region-selected', null),
});

// 二期：学习笔记选择窗（悬浮窗/主面板录音前调用）
contextBridge.exposeInMainWorld('llNotePicker', {
  /** 弹出独立选择窗；resolve {action:'open'|'new', path, name} 或 null（取消） */
  open: () => ipcRenderer.invoke('notepicker:open'),
});

// 电脑小智（2026-11-05）：语音上课。协议/编解码/打断全在主进程 xz_voice.js，
// 本页只做：采集帧上行（xz:mic）、收下行播放/事件（xz:play/hold/resume/flush/evt）、控制按钮。
contextBridge.exposeInMainWorld('xzVoice', {
  openPanel: () => ipcRenderer.invoke('xz:openPanel'),
  /** 黑板页入口：弹语音窗并自动开始上课（2026-11-05 入口合并） */
  openAndStart: () => ipcRenderer.invoke('xz:openPanelStart'),
  /** 只读订阅课堂状态（主进程 relay，无控制能力，远程内容安全） */
  onState: (cb) => {
    const l = (_e, s) => cb(s);
    ipcRenderer.on('xz:voice-state', l);
    return () => ipcRenderer.removeListener('xz:voice-state', l);
  },
  register: () => ipcRenderer.invoke('xz:register'),
  state: () => ipcRenderer.invoke('xz:state'),
  start: () => ipcRenderer.invoke('xz:start'),
  stop: () => ipcRenderer.invoke('xz:stop'),
  ctl: (cmd, arg) => ipcRenderer.invoke('xz:ctl', cmd, arg),
  /** 上行一帧 16k Int16LE PCM（ArrayBuffer，960 样本/60ms），与 llAsr.sendChunk 同模式 */
  mic: (arrayBuffer) => ipcRenderer.send('xz:mic', arrayBuffer),
  /** 订阅面板下行：cb(channel, payload)，channel ∈ play|hold|resume|flush|evt|autostart */
  onPanel: (cb) => {
    const chans = ['xz:play', 'xz:hold', 'xz:resume', 'xz:flush', 'xz:evt', 'xz:autostart'];
    const bound = chans.map((ch) => {
      const l = (_e, p) => cb(ch.slice(3), p);
      ipcRenderer.on(ch, l);
      return [ch, l];
    });
    return () => bound.forEach(([ch, l]) => ipcRenderer.removeListener(ch, l));
  },
});

// 选择页专用（note_picker.html）
contextBridge.exposeInMainWorld('llNotePickerSel', {
  choose: (sel) => ipcRenderer.send('notepicker:choose', sel),
  cancel: () => ipcRenderer.send('notepicker:choose', null),
});

// 桌面陪学宠物（2026-11-28，pet://local 页专用）：纯展示最小桥。
// 只读事件 + 形象管理；语音控制能力一律不暴露（主进程 handler 另有 sender 闸，
// 远程主窗即使拿到同名桥也会被拒）。testInject 仅主进程 LL_PET_TEST=1 时生效。
contextBridge.exposeInMainWorld('llPet', {
  /** 订阅首屏初始化：cb({model, mode, models}) */
  onInit: (cb) => {
    const l = (_e, p) => cb(p);
    ipcRenderer.on('pet:init', l);
    return () => ipcRenderer.removeListener('pet:init', l);
  },
  /** 订阅驱动事件：cb({kind:'expr|bubble|level|silence|barge|switch|mode|lesson', ...}) */
  onEvt: (cb) => {
    const l = (_e, p) => cb(p);
    ipcRenderer.on('pet:evt', l);
    return () => ipcRenderer.removeListener('pet:evt', l);
  },
  list: () => ipcRenderer.invoke('pet:list'),
  /** 页监听就绪后反向握手：主进程收到才推 pet:init（避开 did-finish-load 早于 ESM 订阅的竞态） */
  booted: () => ipcRenderer.invoke('pet:booted'),
  activate: (id) => ipcRenderer.invoke('pet:activate', id),
  importModel: () => ipcRenderer.invoke('pet:import'),
  setMode: (m) => ipcRenderer.invoke('pet:mode', m),
  /** 自绘拖动：上报屏幕坐标增量（渲染层 rAF 合帧后发，主进程钳屏后 setPosition） */
  dragMove: (dx, dy) => ipcRenderer.send('pet:drag-move', dx, dy),
  /** 拖把手缩放：上报目标宽高（主进程等比钳位 1~2.5x 并持久化 scale） */
  resize: (w, h) => ipcRenderer.send('pet:resize', w, h),
  close: () => ipcRenderer.invoke('pet:close'),
  setBoot: (on) => ipcRenderer.invoke('pet:boot', on),
  testInject: (evt) => ipcRenderer.invoke('pet:test-inject', evt),
});

// 设置页专用（主窗）：桌面宠物面板控制（2026-11-28）。与宠物窗的 llPet 分开：
// 走独立通道 pet:ctl，主进程只认 sender=主窗；语音/形象导入能力不从这里暴露。
contextBridge.exposeInMainWorld('llPetCtl', {
  status: () => ipcRenderer.invoke('pet:ctl', 'status'),
  show: () => ipcRenderer.invoke('pet:ctl', 'show'),
  hide: () => ipcRenderer.invoke('pet:ctl', 'hide'),
  setMode: (m) => ipcRenderer.invoke('pet:ctl', 'mode', m),
  setBoot: (on) => ipcRenderer.invoke('pet:ctl', 'boot', on),
});
