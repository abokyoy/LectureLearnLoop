// 真实用户路径复现：选学科 → 点"梳理知识点"按钮 → 点"技能树"Tab → 点"线性路径"Tab → 取证截图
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
    // 页面重建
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
    // ① 真实选学科（脑图视图）
    await feval("selectSubject('机器学习'); true;");
    await sleep(5);
    const s1 = await feval("({mindNodes: document.querySelectorAll('#mindmapSvg .node').length, lpBtn: !!document.getElementById('generateLearningPathBtn')})");
    console.log('step1 脑图:', JSON.stringify(s1));
    // ② 真实点击"梳理知识点"按钮
    await feval("(function(){ document.getElementById('generateLearningPathBtn').click(); return true; })()");
    let linOk = false;
    for (let i = 0; i < 30; i++) {
        const c = await feval("document.querySelectorAll('#mindmapSvg .learning-node').length");
        if (c > 0) { linOk = true; break; }
        await sleep(1);
    }
    await sleep(3);
    const s2 = await feval(`(function(){ return { mode: currentLpViewMode, nodes: document.querySelectorAll('#mindmapSvg .learning-node').length,
        vb: document.getElementById('mindmapSvg').getAttribute('viewBox') }; })()`);
    console.log('step2 梳理知识点后(线性):', JSON.stringify(s2), 'appeared=' + linOk);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_real_a_linear.png'.replace('.png', '.jpg'));
    // ③ 真实点击"技能树"Tab
    await feval("(function(){ document.getElementById('lpTabTree').click(); return true; })()");
    let treeOk = false;
    for (let i = 0; i < 60; i++) {
        const c = await feval("document.querySelectorAll('#mindmapSvg .tree-card').length");
        if (c > 0) { treeOk = true; break; }
        await sleep(1);
    }
    await sleep(2);
    const s3 = await feval(`(function(){ return { mode: currentLpViewMode, cards: document.querySelectorAll('#mindmapSvg .tree-card').length,
        vb: document.getElementById('mindmapSvg').getAttribute('viewBox') }; })()`);
    console.log('step3 技能树:', JSON.stringify(s3), 'appeared=' + treeOk);
    // ④ 真实点击"线性路径"Tab —— 用户报空白处
    await feval("(function(){ document.getElementById('lpTabLinear').click(); return true; })()");
    await sleep(6);
    const s4 = await feval(`(function(){ const d = document;
        const nodes = d.querySelectorAll('#mindmapSvg .learning-node');
        const svgEl = d.getElementById('mindmapSvg');
        const sample = [];
        for (let i = 0; i < Math.min(4, nodes.length); i++) sample.push(nodes[i].getAttribute('transform'));
        let vis = false;
        if (nodes.length) { const r = nodes[0].getBoundingClientRect(); vis = r.width > 0 && r.height > 0; }
        return { mode: currentLpViewMode, nodes: nodes.length, sample, firstVisible: vis,
            vb: svgEl.getAttribute('viewBox'), gT: d.querySelector('#mindmapSvg > g').getAttribute('transform'),
            actual: lpActualSize, dataNodes: currentLearningPathData && currentLearningPathData.nodes ? currentLearningPathData.nodes.length : -1 }; })()`);
    console.log('step4 切回线性:', JSON.stringify(s4, null, 1));
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_real_b_backtolinear.jpg');
    ws.close();
    process.exit(0);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
