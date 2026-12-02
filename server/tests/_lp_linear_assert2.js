// 线性路径卡片化改造断言（v2：鱼骨卡片版）+ n1 防回归 + 交互验证 + 截图
// 真实路径：进练习页 → 选学科 → 点"梳理知识点"（缓存数据）→ 逐项断言
const fs = require('fs');
const http = require('http');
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
                if (m.result && m.result.data) { fs.writeFileSync(file, Buffer.from(m.result.data, 'base64')); resolve(file); }
                else reject(new Error('no data'));
            }
        };
        ws.on('message', h);
        ws.send(JSON.stringify({ id, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 72 } }));
        setTimeout(() => { ws.removeListener('message', h); reject(new Error('shot timeout')); }, 60000);
    });
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));
const R = [];
function check(name, ok, detail) {
    R.push({ name, ok: !!ok, detail });
    console.log((ok ? 'PASS' : 'FAIL') + '  ' + name + (detail !== undefined ? '  [' + JSON.stringify(detail) + ']' : ''));
}

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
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

    // 导航 + 进练习页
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
    await sleep(4);
    // 真实点击"梳理知识点"（走缓存）
    await feval("(function(){ document.getElementById('generateLearningPathBtn').click(); return true; })()");
    for (let i = 0; i < 30; i++) { if (await feval("document.querySelectorAll('#mindmapSvg .learning-node').length") > 0) break; await sleep(1); }
    await sleep(2);

    // ===== A. 线性卡片化结构断言 =====
    const a1 = await feval(`(function(){ const d = document;
        const dataN = currentLearningPathData.nodes.length;
        const nodes = d.querySelectorAll('#mindmapSvg .learning-node').length;
        const cards = d.querySelectorAll('#mindmapSvg .learning-node .tree-card').length;
        const circles = d.querySelectorAll('#mindmapSvg .learning-node circle').length;
        const paths = d.querySelectorAll('#mindmapSvg path.learning-link').length;
        const mainPaths = Array.from(d.querySelectorAll('#mindmapSvg path.learning-link')).filter(p => p.getAttribute('stroke') === '#FF9800').length;
        const curvedBranch = Array.from(d.querySelectorAll('#mindmapSvg path.learning-link')).filter(p => /^M[-\\d.,]+C/.test(p.getAttribute('d') || '')).length;
        const oldLegend = !!d.querySelector('#mindmapSvg .learning-path-legend');
        const legendVisible = !d.getElementById('learningLegendCard').classList.contains('hidden');
        return {dataN, nodes, cards, circles, paths, mainPaths, curvedBranch, oldLegend, legendVisible, edges: globalEdges.length}; })()`);
    check('A1 节点组=数据节点', a1.nodes === a1.dataN && a1.dataN > 0, a1);
    check('A2 每节点一张 tree-card', a1.cards === a1.nodes, { cards: a1.cards, nodes: a1.nodes });
    check('A3 无旧 circle 节点', a1.circles === 0, a1.circles);
    check('A4 连线路径=有效边', a1.paths === a1.edges, { paths: a1.paths, edges: a1.edges });
    check('A5 主线橙色带箭头', a1.mainPaths > 0, a1.mainPaths);
    check('A6 分支为曲线(C)', a1.curvedBranch > 0, a1.curvedBranch);
    check('A7 旧SVG图例已除+HTML图例可见', !a1.oldLegend && a1.legendVisible, a1);

    // ===== B. n1 防回归：Tab 反复切换 3 轮 =====
    let cycleOk = true, cycleDetail = [];
    for (let i = 0; i < 3; i++) {
        await feval("document.getElementById('lpTabTree').click(); true;");
        await sleep(2);
        const tc = await feval("document.querySelectorAll('#mindmapSvg .tree-card').length");
        await feval("document.getElementById('lpTabLinear').click(); true;");
        await sleep(2);
        const ln = await feval("document.querySelectorAll('#mindmapSvg .learning-node').length");
        cycleDetail.push({ round: i + 1, treeCards: tc, linearNodes: ln });
        if (tc === 0 || ln !== a1.nodes) cycleOk = false;
    }
    check('B1 树↔线性切换3轮不空白', cycleOk, cycleDetail);

    // ===== C. 交互：点 stage 高亮 → 背景点击复位 =====
    const c0 = await feval(`(function(){ const d = document;
        const stage = globalNodes.find(n => n.type === 'stage');
        if (!stage) return {__err:'no stage'};
        const g = d.querySelector('#mindmapSvg .learning-node[data-id="' + stage.id + '"]') ||
                  Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).find(e => e.__data__ === stage || (e.__data__ && e.__data__.id === stage.id));
        if (!g) return {__err:'stage group not found'};
        g.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        return {stageId: stage.id}; })()`);
    await sleep(1);
    const c1 = await feval(`(function(){ const d = document;
        const ops = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).map(e => e.style.opacity);
        const dimmed = ops.filter(o => o === '0.2').length;
        const full = ops.filter(o => o === '1' || o === '' || o === '1.0').length;
        return {dimmed, full, total: ops.length}; })()`);
    check('C1 点stage后无关卡片淡化', c1.dimmed > 0 && c1.full > 0 && c1.full < c1.total, { c0, c1 });
    await feval("(function(){ resetHighlight(); return true; })()");
    await sleep(1);
    const c2 = await feval(`(function(){ const d = document;
        const ops = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).map(e => e.style.opacity);
        return {dimmed: ops.filter(o => o === '0.2').length}; })()`);
    check('C2 复位后无淡化残留', c2.dimmed === 0, c2);

    // ===== C3. 评审修复回归：高亮后切 Tab 再点同一 stage 应直接高亮（而非空转复位）=====
    await feval(`(function(){ const d = document;
        const g = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).find(e => e.__data__ && e.__data__.type === 'stage');
        g.dispatchEvent(new MouseEvent('click', {bubbles: true})); return true; })()`);
    await sleep(1);
    await feval("document.getElementById('lpTabTree').click(); true;"); await sleep(2);
    await feval("document.getElementById('lpTabLinear').click(); true;"); await sleep(2);
    const c3a = await feval(`(function(){ const d = document;
        const g = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).find(e => e.__data__ && e.__data__.type === 'stage' && e.__data__.id === 'stage1');
        g.dispatchEvent(new MouseEvent('click', {bubbles: true})); return true; })()`);
    await sleep(1);
    const c3 = await feval(`(function(){ const d = document;
        const ops = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).map(e => e.style.opacity);
        const info = d.getElementById('stageInfoBox');
        return {dimmed: ops.filter(o => o === '0.2').length, full: ops.filter(o => o === '1' || o === '' || o === '1.0').length,
            infoShown: !!info, infoText: info ? info.textContent.slice(0, 40) : ''}; })()`);
    check('C3 跨Tab再点同stage直接高亮', c3.dimmed > 0 && c3.full > 0 && c3.full < 73, c3);
    // 阶段信息框计数不含主线相邻节点（评审修复1）：stage1 高亮数应 = 1 stage + 其子知识点
    const c3expect = await feval(`(function(){ const s = globalNodes.find(n => n.id === 'stage1');
        let c = 0; globalEdges.forEach(e => { if (e.kind !== 'main' && (e.s.id === s.id || e.t.id === s.id)) c++; });
        return {children: c, full: Array.from(document.querySelectorAll('#mindmapSvg .learning-node')).filter(e => { const o = e.style.opacity; return o === '1' || o === '' || o === '1.0'; }).length}; })()`);
    check('C4 高亮集不含主线相邻阶段(full=children+1)', c3expect.full === c3expect.children + 1, c3expect);
    await feval("(function(){ resetHighlight(); return true; })()"); await sleep(1);

    // ===== D. 悬停 tooltip =====
    const d1 = await feval(`(function(){ const d = document;
        const kp = Array.from(d.querySelectorAll('#mindmapSvg .learning-node')).find(e => e.__data__ && e.__data__.type === 'existing_kp');
        if (!kp) return {__err:'no kp'};
        kp.dispatchEvent(new MouseEvent('mouseover', {bubbles: true, clientX: 400, clientY: 300}));
        const tip = d.getElementById('lpTooltip');
        const r = { vis: tip && !tip.classList.contains('hidden'), text: tip ? tip.textContent.slice(0, 80) : '' };
        kp.dispatchEvent(new MouseEvent('mouseout', {bubbles: true}));
        r.hiddenAfter = tip.classList.contains('hidden');
        return r; })()`);
    check('D1 悬停卡片出tooltip且可隐藏', d1.vis && d1.hiddenAfter && d1.text.length > 2, d1);

    // ===== E. 截图：全图适配 + 实际大小（可读性） =====
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_v2_linear_fit.jpg');
    await feval("(function(){ toggleLpActualSize(); return true; })()");
    await sleep(1);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_v2_linear_actual.jpg');
    await feval("(function(){ toggleLpActualSize(); return true; })()");
    await feval("document.getElementById('lpTabTree').click(); true;");
    await sleep(2);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/lp_v2_tree.jpg');
    await feval("document.getElementById('lpTabLinear').click(); true;");
    await sleep(1);

    const fails = R.filter(r => !r.ok);
    console.log('\nRESULT: ' + (fails.length === 0 ? 'ALL PASS (' + R.length + ')' : 'FAILED ' + fails.length + '/' + R.length));
    fs.writeFileSync(__dirname + '/_lp_linear_assert2_result.txt',
        R.map(r => (r.ok ? 'PASS' : 'FAIL') + ' ' + r.name + ' ' + JSON.stringify(r.detail)).join('\n'), 'utf8');
    ws.close();
    process.exit(fails.length === 0 ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
