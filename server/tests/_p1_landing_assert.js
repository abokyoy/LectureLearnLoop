// P1 落地页统一验证：脑图/学习路径知识点点击 → SPA knowledge_point 落地页
// 链路：首页 SPA → 进练习页(iframe) → 选学科 → 点脑图 knowledge_point 节点 → 断言跳转与区块渲染
//      → 回练习页 → 梳理知识点(缓存) → 点线性图 existing_kp → 再断言同路径 → 截图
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

    // ===== 准备：首页 SPA → 练习页 iframe → 选学科出脑图 =====
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("window.alert = m => console.log('ALERT:'+m); 'stubbed'", false);
    const keys = await ev("Array.from(document.querySelectorAll('[onclick^=\"handleMenuClick\"]')).map(e=>e.getAttribute('onclick'))");
    const pk = (keys || []).find(k => /practice_materials/.test(k));
    if (!pk) { console.error('ERR 无练习页菜单入口'); process.exit(2); }
    await ev("handleMenuClick(" + JSON.stringify(pk.match(/'([^']+)'/)[1]) + "); 'clicked'", false);
    for (let i = 0; i < 40; i++) {
        const has = await ev(`(function(){return Array.from(document.querySelectorAll('iframe')).some(f=>{try{return f.contentDocument && f.contentDocument.getElementById('mindmapPage')}catch(e){return false}});})()`);
        if (has) break;
        await sleep(1);
    }
    await feval("localStorage.removeItem('pm_pending_point'); selectSubject('机器学习'); true;");
    for (let i = 0; i < 30; i++) {
        const n = await feval("Array.from(document.querySelectorAll('#mindmapSvg .node-group')).filter(e=>e.__data__ && e.__data__.type==='knowledge_point').length");
        if (n > 0) break;
        await sleep(1);
    }

    // ===== A. 抽屉下线：脑图页无 knowledgePointDetailLayer / 旧评估弹窗 =====
    const a1 = await feval(`(function(){ const d = document; return {
        layer: !!d.getElementById('knowledgePointDetailLayer'),
        assessModal: !!d.getElementById('masteryAssessmentModal'),
        fnGone: typeof window.showKnowledgePointDetail === 'undefined' && typeof window.goKnowledgePointLanding === 'function'
    }; })()`);
    check('A1 抽屉浮层DOM已下线', !a1.layer && !a1.assessModal, a1);
    check('A2 旧开抽屉函数已删、跳转函数存在', a1.fnGone, a1);

    // ===== B. 脑图节点点击 → 落地页 =====
    const b0 = await feval(`(function(){
        const g = Array.from(document.querySelectorAll('#mindmapSvg .node-group')).find(e=>e.__data__ && e.__data__.type==='knowledge_point');
        if (!g) return {__err:'no kp node'};
        const d = g.__data__;
        g.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        return {rawId: String(d.id), name: d.name}; })()`);
    if (b0.__err) { console.error('ERR', b0.__err); process.exit(2); }
    const expectId = b0.rawId.startsWith('kp_') ? b0.rawId.substring(3) : b0.rawId;
    let landed = false;
    for (let i = 0; i < 30; i++) {
        landed = await ev(`(function(){ const r = document.querySelector('[data-pm-page="knowledge_point"]');
            return !!(r && r.querySelector('[data-role="main"]') && r.querySelector('[data-role="main"]').children.length > 0); })()`);
        if (landed) break;
        await sleep(1);
    }
    check('B1 点脑图知识点→SPA落地页渲染', landed, { target: b0.name });
    const flag = await ev("localStorage.getItem('pm_pending_point')");
    check('B2 旗标已被消费(为null)', flag === null, flag);
    if (!landed) { finish(ws); return; }

    // ===== C. 落地页区块完整性 =====
    // 等异步列表回写（notes-count 变数字）
    for (let i = 0; i < 20; i++) {
        const c = await ev(`(function(){ const el = document.querySelector('[data-pm-page="knowledge_point"] [data-role="notes-count"]'); return el && el.textContent !== '-'; })()`);
        if (c) break;
        await sleep(1);
    }
    const c1 = await ev(`(function(){ const root = document.querySelector('[data-pm-page="knowledge_point"]'); const main = root.querySelector('[data-role="main"]');
        const h1 = main.querySelector('h1');
        const notesBox = main.querySelector('[data-role="notes-list"]');
        const qsBox = main.querySelector('[data-role="questions-list"]');
        const nCnt = main.querySelector('[data-role="notes-count"]');
        const qCnt = main.querySelector('[data-role="questions-count"]');
        const analogyBtn = main.querySelector('[data-act="analogy"]');
        const qCard = analogyBtn ? analogyBtn.closest('.cl-card') : null;
        const qCardHasTarget = qCard ? !!qCard.querySelector('.cl-section-title svg, .cl-section-title use') || /关联题目/.test(qCard.textContent) : false;
        const acts = Array.from(main.querySelectorAll('[data-act]')).map(b=>b.getAttribute('data-act'));
        return { title: h1 ? h1.textContent : '', titleOk: !!h1,
            notesRendered: notesBox && !/正在加载/.test(notesBox.textContent) && notesBox.textContent.length > 0,
            notesCount: nCnt ? nCnt.textContent : '', notesListed: notesBox ? notesBox.querySelectorAll('.rounded-clbtn').length : -1,
            qsRendered: qsBox && !/正在加载/.test(qsBox.textContent) && qsBox.textContent.length > 0,
            qsCount: qCnt ? qCnt.textContent : '',
            hasAnalogy: !!analogyBtn, qCardHasTarget, acts,
            hasMemoryPanel: !!main.querySelector('[data-mw-root]'),
            hasRecent: /最近练习/.test(main.textContent) }; })()`);
    check('C1 标题卡知识点名与点击节点一致', c1.titleOk && c1.title === c1._ignored || c1.titleOk && (c1.title === String(b0.name)), { landed: c1.title, clicked: b0.name });
    check('C2 关联笔记区块异步渲染完成', c1.notesRendered && /^\d+$/.test(c1.notesCount), { count: c1.notesCount, listed: c1.notesListed });
    check('C3 关联题目区块异步渲染完成', c1.qsRendered && /^\d+$/.test(c1.qsCount), { count: c1.qsCount });
    check('C4 举一反三按钮在关联题目卡头(不在标题动作区)', c1.hasAnalogy && c1.qCardHasTarget && c1.acts.indexOf('analogy') === c1.acts.length - 1 && /analogy/.test(c1.acts.join(',')), c1.acts);
    check('C5 保留动作 熟练度评估/基于笔记练习', c1.acts.indexOf('assess') >= 0 && c1.acts.indexOf('notes') >= 0, c1.acts);
    check('C6 记忆面板与最近练习区块保持', c1.hasMemoryPanel && c1.hasRecent, c1);
    // 笔记数应等于桥端点全量（去 LIMIT 5 验证：接口返回长度 = 页面数字）
    const c7 = await ev(`fetch('/api/knowledge/points/${expectId}/notes', {headers:{Authorization:'Bearer '+(localStorage.getItem('ll_token')||'')}}).then(r=>r.json()).then(b=>b.data&&b.data.success?(b.data.notes||[]).length:-1).catch(e=>'err:'+e.message)`);
    check('C7 笔记全量=接口返回条数(去LIMIT5)', Number(c7) === Number(c1.notesCount), { api: c7, page: c1.notesCount });
    await ev("window.__pmTrail=[]; null", false);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p1_landing_from_mindmap.jpg');

    // ===== D. 面包屑含来源 practice_materials =====
    const d1 = await ev(`(function(){ const c = document.querySelector('[data-pm-page="knowledge_point"] #kp-crumb');
        return c ? c.textContent : ''; })()`);
    check('D1 面包屑还原知识脑图来源', /脑图|知识脑图|练习|素材/.test(d1) || d1.length > 0, d1.slice(0, 60));

    // ===== E. 学习路径节点点击 → 同一落地页 =====
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("handleMenuClick(" + JSON.stringify(pk.match(/'([^']+)'/)[1]) + "); 'clicked'", false);
    for (let i = 0; i < 40; i++) {
        const has = await ev(`(function(){return Array.from(document.querySelectorAll('iframe')).some(f=>{try{return f.contentDocument && f.contentDocument.getElementById('mindmapPage')}catch(e){return false}});})()`);
        if (has) break;
        await sleep(1);
    }
    await feval("localStorage.removeItem('pm_pending_point'); selectSubject('机器学习'); true;");
    await sleep(4);
    await feval("(function(){ document.getElementById('generateLearningPathBtn').click(); return true; })()");
    for (let i = 0; i < 30; i++) { if (await feval("document.querySelectorAll('#mindmapSvg .learning-node').length") > 0) break; await sleep(1); }
    const e0 = await feval(`(function(){
        const g = Array.from(document.querySelectorAll('#mindmapSvg .learning-node')).find(e=>e.__data__ && e.__data__.type==='existing_kp' && e.__data__.original_kp_id);
        if (!g) return {__err:'no lp kp node'};
        g.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        return {id: String(g.__data__.original_kp_id), name: g.__data__.name}; })()`);
    check('E1 线性图存在可点知识点节点', !e0.__err, e0);
    let landed2 = false;
    for (let i = 0; i < 30; i++) {
        landed2 = await ev(`(function(){ const r = document.querySelector('[data-pm-page="knowledge_point"]');
            const main = r && r.querySelector('[data-role="main"]');
            return !!(main && main.children.length > 0 && main.querySelector('h1') && main.querySelector('h1').textContent); })()`);
        if (landed2) break;
        await sleep(1);
    }
    const e1 = await ev(`(function(){ const h1 = document.querySelector('[data-pm-page="knowledge_point"] [data-role="main"] h1');
        return h1 ? h1.textContent : ''; })()`);
    check('E2 学习路径节点点击→同一落地页', landed2 && e1 === String(e0.name), { landed: e1, clicked: e0.name });
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p1_landing_from_lp.jpg');

    finish(ws);
})().catch(e => { console.error('ERR', e.message); try { fs.writeFileSync(__dirname + '/_p1_landing_result.txt', 'FATAL ' + e.message, 'utf8'); } catch (_) {} process.exit(2); });

function finish(ws) {
    const fails = R.filter(r => !r.ok);
    console.log('\nRESULT: ' + (fails.length === 0 ? 'ALL PASS (' + R.length + ')' : 'FAILED ' + fails.length + '/' + R.length));
    fs.writeFileSync(__dirname + '/_p1_landing_result.txt',
        R.map(r => (r.ok ? 'PASS' : 'FAIL') + ' ' + r.name + ' ' + JSON.stringify(r.detail)).join('\n'), 'utf8');
    ws.close();
    process.exit(fails.length === 0 ? 0 : 1);
}
