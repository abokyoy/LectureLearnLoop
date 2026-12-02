// 截图：技能树"实际大小"模式（1:1 字应清晰可读），复用已注入页面状态
const http = require('http');
const fs = require('fs');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');

function getTargets() {
    return new Promise((res, rej) => {
        http.get('http://127.0.0.1:9222/json', r => {
            let b = ''; r.on('data', d => b += d); r.on('end', () => res(JSON.parse(b)));
        }).on('error', rej);
    });
}
let mid = 0;
function makeEval(ws) {
    return function (expression) {
        return new Promise((resolve, reject) => {
            const id = ++mid;
            const h = (buf) => {
                const m = JSON.parse(buf.toString());
                if (m.id === id) {
                    ws.removeListener('message', h);
                    if (m.error) reject(new Error(JSON.stringify(m.error)));
                    else resolve(m.result && m.result.result ? m.result.result.value : undefined);
                }
            };
            ws.on('message', h);
            ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true } }));
        });
    };
}
function shot(ws, file) {
    return new Promise((resolve, reject) => {
        const id = ++mid;
        const h = (buf) => {
            const m = JSON.parse(buf.toString());
            if (m.id === id) {
                ws.removeListener('message', h);
                if (m.result && m.result.data) { fs.writeFileSync(file, Buffer.from(m.result.data, 'base64')); resolve(file); }
                else reject(new Error('no data'));
            }
        };
        ws.on('message', h);
        ws.send(JSON.stringify({ id, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 75, captureBeyondViewport: true } }));
        setTimeout(() => { ws.removeListener('message', h); reject(new Error('shot timeout')); }, 45000);
    });
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url));
    console.log('target:', page.url);
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    // 后台窗口不产新帧会导致 captureScreenshot 超时，先置顶
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    const ev = makeEval(ws);
    const feval = (expr) => ev(
        "(function(){var fs=Array.from(document.querySelectorAll('iframe'));" +
        "var f=fs.find(x=>{try{return x.contentDocument&&x.contentDocument.getElementById('mindmapPage')}catch(e){return false}});" +
        "if(!f) return {__err:'no iframe'}; return f.contentWindow.eval(" + JSON.stringify(expr) + ");})()"
    );
    // 切到树视图 + 实际大小模式
    const st = await feval(`(function(){
        switchLpViewMode('tree');
        if (!lpActualSize) toggleLpActualSize();
        return { mode: currentLpViewMode, actual: lpActualSize,
                 vb: document.getElementById('mindmapSvg').getAttribute('viewBox') }; })()`);
    console.log('state:', JSON.stringify(st));
    await sleep(1.5);
    const f = await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_tree_actual.jpg');
    console.log('shot:', f);
    // 恢复全图模式，避免影响后续
    await feval("(function(){ if (lpActualSize) toggleLpActualSize(); return true; })()");
    ws.close();
    process.exit(0);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
