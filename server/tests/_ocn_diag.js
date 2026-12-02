// 定向诊断：noteEdShow 实际行为
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
const fs = require('fs');
const OUT = 'e:/LLM/LectureLearnLoop/server/logs/_ocn_diag.json';
function getTargets() { return new Promise((res, rej) => { http.get('http://127.0.0.1:9222/json', r => { let b = ''; r.on('data', d => b += d); r.on('end', () => res(JSON.parse(b))); }).on('error', rej); }); }
let mid = 0;
function makeEval(ws) { return function (expression, awaitP = true) { return new Promise((resolve, reject) => { const id = ++mid; const h = (buf) => { const m = JSON.parse(buf.toString()); if (m.id === id) { ws.removeListener('message', h); if (m.error) reject(new Error(JSON.stringify(m.error))); else if (m.result && m.result.exceptionDetails) reject(new Error('page-err: ' + JSON.stringify(m.result.exceptionDetails).slice(0, 500))); else resolve(m.result && m.result.result ? m.result.result.value : undefined); } }; ws.on('message', h); ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: awaitP } })); }); }; }
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));

(async () => {
    const log = {};
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);

    log.d = await ev(`(function(){
        var mounts = document.querySelectorAll('#note-editor-mount');
        var m = document.getElementById('note-editor-mount');
        var ec = document.getElementById('edit-content');
        var out = { mountCount: mounts.length, mClass: m && m.className, ecClass: ec && ec.className, isMode: (typeof isEditMode!=='undefined')?isEditMode:'N/A' };
        // 直接探测 noteEdActive / noteEd 状态（这些是闭包局部，页面上不可见，用 window 兜底）
        out.hasVD = !!(m && m.__vd);
        out.vdReady = (m && m.__vd) ? !!m.__vd.vditor : null;
        // 手动跑一次 noteEdShow（noteEdShow 是闭包局部，不在 window，无法调用）→ 改为直接操作 DOM 复现
        return out;
    })()`);

    // 检查 noteEdShow 是否在闭包内、能否通过重新触发 switchToEdit 观察
    log.d2 = await ev(`(function(){
        // 找所有含 vditor 的节点，看它真正的父链
        var v = document.querySelector('#note-editor-mount .vditor');
        if (!v) return { noVditorInMount: true, anyVditor: !!document.querySelector('.vditor') };
        var r = v.getBoundingClientRect();
        var mnt = document.getElementById('note-editor-mount');
        var cs = getComputedStyle(mnt);
        var csV = getComputedStyle(v);
        return {
            mountDisplay: cs.display, mountVisibility: cs.visibility, mountH: cs.height,
            vdDisplay: csV.display, vdH: r.height, vdTop: r.top,
            mountHiddenClass: mnt.classList.contains('hidden'),
            parentChainHidden: (function(){var p=mnt,hid=[];while(p){var c=getComputedStyle(p);if(c.display==='none')hid.push((p.id||p.className)+'=none');p=p.parentElement;}return hid;})()
        };
    })()`);

    fs.writeFileSync(OUT, JSON.stringify(log, null, 2));
    console.log('DONE');
    ws.close();
})().catch(e => { fs.writeFileSync(OUT, JSON.stringify({ fatal: e.message, stack: (e.stack||'').slice(0,400) }, null, 2)); console.log('FATAL ' + e.message); process.exit(2); });
