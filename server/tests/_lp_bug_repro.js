// 复现"树→线性切换空白"：注入树数据渲染后切线性，采集 DOM/坐标/viewBox 证据
const http = require('http');
const fs = require('fs');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
const DATA = JSON.parse(fs.readFileSync('e:/LLM/LectureLearnLoop/server/tests/_lp_tree_data.json', 'utf8'));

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
        ws.send(JSON.stringify({ id, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 70, captureBeyondViewport: true } }));
        setTimeout(() => { ws.removeListener('message', h); reject(new Error('shot timeout')); }, 45000);
    });
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url));
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    const ev = makeEval(ws);
    const feval = (expr) => ev(
        "(function(){var fs=Array.from(document.querySelectorAll('iframe'));" +
        "var f=fs.find(x=>{try{return x.contentDocument&&x.contentDocument.getElementById('mindmapPage')}catch(e){return false}});" +
        "if(!f) return {__err:'no iframe'}; return f.contentWindow.eval(" + JSON.stringify(expr) + ");})()"
    );
    // 重建页面流程（同断言脚本）
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("window.alert = m => console.log('ALERT:'+m); window.confirm = () => true; 'stubbed'", false);
    const keys = await ev("Array.from(document.querySelectorAll('[onclick^=\"handleMenuClick\"]')).map(e=>e.getAttribute('onclick'))");
    const pk = (keys || []).find(k => /practice_materials/.test(k));
    await ev("handleMenuClick(" + JSON.stringify(pk.match(/'([^']+)'/)[1]) + "); 'clicked'", false);
    for (let i = 0; i < 40; i++) {
        const has = await ev(`(function(){return Array.from(document.querySelectorAll('iframe')).some(f=>{try{return f.contentDocument && f.contentDocument.getElementById('mindmapPage')}catch(e){return false}});})()`);
        if (has) break;
        await sleep(1);
    }
    await feval("selectSubject('机器学习'); true;");
    await sleep(3);
    // 注入数据 → 先渲染树
    await feval(`(function(){
        currentLearningPathData = ${JSON.stringify(DATA)};
        switchToLearningPathView();
        currentLpViewMode = 'tree';
        _lpTreeUpgradeTried = true;
        renderCurrentLpView();
        return true; })()`);
    await sleep(2);
    const treeChk = await feval("({cards: document.querySelectorAll('.tree-card').length, vb: document.getElementById('mindmapSvg').getAttribute('viewBox')})");
    console.log('tree:', JSON.stringify(treeChk));
    // 真实切线性（走 switchLpViewMode，与用户点击一致）
    await feval("(function(){ switchLpViewMode('linear'); return true; })()");
    await sleep(5);
    // 取证：DOM 数量 / viewBox / 节点坐标样本 / simulation 状态
    const ev1 = await feval(`(function(){ const d = document;
        const svgEl = d.getElementById('mindmapSvg');
        const nodes = d.querySelectorAll('#mindmapSvg .learning-node');
        const sample = [];
        for (let i = 0; i < Math.min(5, nodes.length); i++) {
            sample.push({ t: nodes[i].getAttribute('transform'), name: (nodes[i].textContent||'').slice(0,10) });
        }
        let nan = 0;
        if (typeof globalNodes !== 'undefined' && globalNodes) {
            globalNodes.forEach(n => { if (!isFinite(n.x) || !isFinite(n.y)) nan++; });
        }
        return {
            vb: svgEl.getAttribute('viewBox'),
            cw: svgEl.clientWidth,
            nodeCount: nodes.length,
            linkCount: d.querySelectorAll('#mindmapSvg line, #mindmapSvg path').length,
            gTransform: (d.querySelector('#mindmapSvg > g') || {}).getAttribute ? d.querySelector('#mindmapSvg > g').getAttribute('transform') : null,
            sample, nanCount: nan,
            globalNodesCount: (typeof globalNodes !== 'undefined' && globalNodes) ? globalNodes.length : -1,
            actual: lpActualSize,
            contentSize: JSON.stringify(_lpContentSize),
            focus: JSON.stringify(_lpContentFocus),
        }; })()`);
    console.log('linear evidence:', JSON.stringify(ev1, null, 1));
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_bug_repro.jpg');
    ws.close();
    process.exit(0);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
