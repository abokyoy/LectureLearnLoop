// 技能树/线性图 前端渲染断言（CDP 注入式，参考 md_preview_assert.js）
// 流程：导航 → 进练习页 → iframe(/practice) realm 内 selectSubject → 注入真实缓存数据 → 树形断言+截图 → 线性断言+截图
const fs = require('fs');
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules'); // ws 依赖装在 desktop
const WebSocket = require('ws');

const DATA = JSON.parse(fs.readFileSync('e:/LLM/LectureLearnLoop/server/tests/_lp_tree_data.json', 'utf8'));
const KP = DATA.nodes.filter(n => n.type === 'existing_kp' || n.type === 'supplement_kp');
const DEP_EDGES = KP.reduce((s, n) => s + (n.prerequisites || []).length, 0);
const referenced = new Set();
KP.forEach(n => (n.prerequisites || []).forEach(p => referenced.add(p)));
const FRONTIER = KP.filter(n => !referenced.has(n.id)).length;
const EXPECT_NODES = KP.length + 1;         // + 目标节点
const EXPECT_LINKS = DEP_EDGES + FRONTIER;  // + 叶子→目标
console.log('expected: nodes=' + EXPECT_NODES + ' links=' + EXPECT_LINKS + ' frontier=' + FRONTIER);

function getTargets() {
    return new Promise((res, rej) => {
        http.get('http://127.0.0.1:9222/json', r => {
            let b = ''; r.on('data', d => b += d); r.on('end', () => res(JSON.parse(b)));
        }).on('error', rej);
    });
}

let mid = 0;
function makeEval(ws) {
    return function (expression, awaitP = true) {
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
            ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: awaitP } }));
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
                if (m.result && m.result.data) {
                    fs.writeFileSync(file, Buffer.from(m.result.data, 'base64'));
                    resolve(file);
                } else reject(new Error('no screenshot data'));
            }
        };
        ws.on('message', h);
        ws.send(JSON.stringify({ id, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 70, captureBeyondViewport: true } }));
        setTimeout(() => reject(new Error('screenshot timeout')), 90000);
    });
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    console.log('target:', page.url);
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    // 后台窗口不产新帧会导致 captureScreenshot 超时，先置顶
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    const ev = makeEval(ws);

    // practice_materials 由 SPA 用 iframe 嵌入 /practice（practice_materials_frame.html）。
    // 在该 iframe realm 内用 contentWindow.eval 执行——间接 eval 于目标 realm 全局作用域编译，
    // 顶层 let 变量可见（P049：不能用 window 属性替代）。
    const feval = (expr) => ev(
        "(function(){var fs=Array.from(document.querySelectorAll('iframe'));" +
        "var f=fs.find(x=>{try{return x.contentDocument&&x.contentDocument.getElementById('mindmapPage')}catch(e){return false}});" +
        "if(!f) return {__err:'no iframe with mindmapPage'};" +
        "return f.contentWindow.eval(" + JSON.stringify(expr) + ");})()"
    );

    // 1) 回到应用根页面
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) {
        const ok = await ev("typeof window.handleMenuClick === 'function'");
        if (ok) break;
        await sleep(1);
    }
    await ev("window.alert = m => console.log('ALERT:'+m); window.confirm = () => true; 'stubbed'", false);

    // 2) 进练习页菜单，等 iframe 内 mindmapPage 就绪
    const keys = await ev("Array.from(document.querySelectorAll('[onclick^=\"handleMenuClick\"]')).map(e=>e.getAttribute('onclick'))");
    console.log('menu keys:', JSON.stringify(keys));
    const pk = (keys || []).find(k => /practice_materials/.test(k)) || (keys || []).find(k => /practice/.test(k));
    if (!pk) throw new Error('practice menu not found');
    await ev("handleMenuClick(" + JSON.stringify(pk.match(/'([^']+)'/)[1]) + "); 'clicked'", false);
    let frameReady = false;
    for (let i = 0; i < 40; i++) {
        const has = await ev(`(function(){
            return Array.from(document.querySelectorAll('iframe')).some(f=>{try{return f.contentDocument && f.contentDocument.getElementById('mindmapPage')}catch(e){return false}}); })()`);
        if (has) { frameReady = true; break; }
        await sleep(1);
    }
    if (!frameReady) throw new Error('mindmapPage iframe not ready in 40s');

    // 3) iframe 内选学科
    const subj = await feval("selectSubject('机器学习'); typeof currentSubjectName !== 'undefined' ? currentSubjectName : 'unknown';");
    console.log('selectSubject done, currentSubjectName =', subj);
    await sleep(3);

    // 4) 注入真实缓存数据并渲染树视图
    const okInj = await feval(`(function(){
        currentLearningPathData = ${JSON.stringify(DATA)};
        switchToLearningPathView();
        currentLpViewMode = 'tree';
        _lpTreeUpgradeTried = true;
        renderCurrentLpView();
        return true; })()`);
    if (okInj !== true) throw new Error('inject failed: ' + JSON.stringify(okInj));
    await sleep(2);

    // 5) 树视图断言（dagre 卡片版：.tree-card 矩形计数、无旧圆圈；tooltip 悬停可见）
    const tree = await feval(`(function(){ const d = document;
        if (typeof dagre === 'undefined' || typeof dagre.layout !== 'function') return {__err: 'dagre not loaded in iframe realm'};
        const nodes = d.querySelectorAll('#mindmapSvg .tree-node').length;
        const cards = d.querySelectorAll('#mindmapSvg .tree-node .tree-card').length;
        const circles = d.querySelectorAll('#mindmapSvg .tree-node circle').length;
        const links = d.querySelectorAll('#mindmapSvg .tree-link').length;
        const curved = d.querySelectorAll('#mindmapSvg path.tree-link').length;
        const oldLegend = !!d.querySelector('#mindmapSvg .learning-path-legend');
        const card = d.getElementById('learningLegendCard');
        const cr = card ? card.getBoundingClientRect() : {width:0,height:0};
        const hidden = card ? card.classList.contains('hidden') : true;
        const items = d.querySelectorAll('#learningLegendItems > div').length;
        const goal = Array.from(d.querySelectorAll('#mindmapSvg .tree-node text')).some(t => /掌握/.test(t.textContent));
        // 悬停提示：对第一个 .tree-node 派发原生 mouseover（d3 监听原生事件）
        const first = d.querySelector('#mindmapSvg .tree-node');
        let tipOk = false, tipText = '';
        if (first) {
            first.dispatchEvent(new MouseEvent('mouseover', {bubbles: true, clientX: 300, clientY: 300}));
            const tip = d.getElementById('lpTooltip');
            tipOk = tip && !tip.classList.contains('hidden');
            tipText = tip ? tip.textContent.slice(0, 60) : '';
            first.dispatchEvent(new MouseEvent('mouseout', {bubbles: true}));
        }
        const tipHidden = (function(){ const tip = d.getElementById('lpTooltip'); return tip && tip.classList.contains('hidden'); })();
        return {nodes, cards, circles, links, curved, oldLegend, hidden, cardW: Math.round(cr.width), cardH: Math.round(cr.height), items, goal, tipOk, tipText, tipHidden}; })()`);
    console.log('TREE:', JSON.stringify(tree));
    const f1 = await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_tree.jpg');
    console.log('shot:', f1);

    // 5b) 实际大小模式：viewBox 宽应等于容器像素宽（1:1 字清晰），切换后恢复
    const sizeT = await feval(`(function(){ const d = document;
        toggleLpActualSize();
        const el = d.getElementById('mindmapSvg');
        const vbActual = el.getAttribute('viewBox');
        const cw = el.clientWidth;
        const btnTxt = document.getElementById('lpSizeToggle').textContent;
        toggleLpActualSize();
        const vbFit = el.getAttribute('viewBox');
        return {vbActual, cw, btnTxt, vbFit}; })()`);
    console.log('SIZE:', JSON.stringify(sizeT));

    // 6) 线性视图断言
    await feval("(function(){ switchLpViewMode('linear'); return true; })()");
    await sleep(4);
    const lin = await feval(`(function(){ const d = document;
        const nodes = d.querySelectorAll('#mindmapSvg .learning-node').length;
        const oldLegend = !!d.querySelector('#mindmapSvg .learning-path-legend');
        const card = d.getElementById('learningLegendCard');
        const hidden = card ? card.classList.contains('hidden') : true;
        const cr = card ? card.getBoundingClientRect() : {width:0};
        return {nodes, oldLegend, hidden, cardW: Math.round(cr.width)}; })()`);
    console.log('LINEAR:', JSON.stringify(lin));
    const f2 = await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_linear.jpg');

    // 7) 判定
    const vbW = sizeT && sizeT.vbActual ? Number(String(sizeT.vbActual).split(/\s+/)[2]) : 0;
    const pass = !tree.__err && !lin.__err &&
        tree.nodes === EXPECT_NODES && tree.cards === EXPECT_NODES && tree.circles === 0 &&
        tree.links === EXPECT_LINKS && tree.curved === EXPECT_LINKS &&
        !tree.oldLegend && !tree.hidden && tree.cardW > 180 && tree.items >= 5 && tree.goal &&
        tree.tipOk && tree.tipHidden && !/-1/.test(tree.tipText || '') &&
        vbW === sizeT.cw && sizeT.vbFit !== sizeT.vbActual &&
        lin.nodes > 0 && !lin.oldLegend && !lin.hidden;
    console.log('RESULT: ' + (pass ? 'PASS' : 'FAIL'));
    ws.close();
    process.exit(pass ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
