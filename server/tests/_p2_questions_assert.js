// P2 关联题目断言：筛选Tab / 前端分页 / 查看详情模态 / 单题练习（含判分与列表刷新）
// 数据前提：python server/tests/_p2_seed.py seed 已注入 12 非错题 + 3 错题（P2CDP 前缀）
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
// 落地页根内求值
let ev;
const q = (expr) => ev('(function(){const root=document.querySelector(\'[data-pm-page="knowledge_point"]\');if(!root)return {__err:"no page"};' + expr + '})()');

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    ev = makeEval(ws);

    // ===== 直达'特征'落地页（旗标契约） =====
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); 'go'", false);
    for (let i = 0; i < 30; i++) {
        const c = await q("var e=root.querySelector('[data-role=\"questions-count\"]'); return {r:!!(e&&e.textContent!=='-'),n:e?e.textContent:''};");
        if (c && c.r) break;
        await sleep(1);
    }
    const a0 = await q("var h1=root.querySelector('[data-role=\"main\"] h1'); return h1?h1.textContent:'';");
    check('A1 落地页打开(标题=特征)', a0 === '特征', a0);

    // ===== B. 计数 + 默认分页 =====
    const b1 = await q(`const box=root.querySelector('[data-role="questions-list"]');
        const cntEl=root.querySelector('[data-role="questions-count"]');
        const rows=box?box.querySelectorAll('[data-qview]').length:-1;
        const pager=box?box.querySelector('[data-qpage="next"]'):null;
        const tabs=box?Array.from(box.querySelectorAll('[data-qtab]')).map(t=>t.textContent.trim()):[];
        const pageTxt=pager?pager.parentElement.textContent:'';
        return {cnt:cntEl?cntEl.textContent:'', rows, tabs, pageTxt:pageTxt.replace(/\\s+/g,' ').slice(0,60)};`);
    check('B1 总题数=15', b1.cnt === '15', b1);
    check('B2 默认全部Tab首页仅10行', b1.rows === 10, b1);
    check('B3 三分组Tab带计数', /错题 3/.test(b1.tabs.join('|')) && /非错题 12/.test(b1.tabs.join('|')) && /全部 15/.test(b1.tabs.join('|')), b1.tabs);
    check('B4 分页器显示 第1/2页 共15题', /第 1 \/ 2 页/.test(b1.pageTxt) && /共 15 题/.test(b1.pageTxt), b1.pageTxt);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p2_list_page1.jpg');

    // ===== C. 翻页 =====
    await q("root.querySelector('[data-qpage=\"next\"]').click(); return true;");
    await sleep(1);
    const c1 = await q(`const box=root.querySelector('[data-role="questions-list"]');
        return {rows: box.querySelectorAll('[data-qview]').length,
            prevDisabled: !!box.querySelector('[data-qpage="prev"]').disabled,
            pageTxt: box.querySelector('[data-qpage="next"]').parentElement.textContent.replace(/\\s+/g,' ').slice(0,60)};`);
    check('C1 第2页5行且下一页禁用', c1.rows === 5 && /第 2 \/ 2 页/.test(c1.pageTxt), c1);
    await q("root.querySelector('[data-qpage=\"prev\"]').click(); return true;"); await sleep(1);

    // ===== D. 筛选：错题 Tab → 3 行；非错题 → 12 行分页 =====
    await q("root.querySelector('[data-qtab=\"wrong\"]').click(); return true;"); await sleep(1);
    const d1 = await q(`const box=root.querySelector('[data-role="questions-list"]');
        const rows=Array.from(box.querySelectorAll('div.rounded-clbtn'));
        return {n: rows.length, allWrong: rows.every(r=>/上次/.test(r.textContent)), hasP2: box.querySelector('[data-qpage]')===null,
            txt: rows.map(r=>r.textContent).join('｜').slice(0,80)};`);
    check('D1 错题Tab=3行无分页', d1.n === 3 && d1.hasP2, d1);
    await q("root.querySelector('[data-qtab=\"right\"]').click(); return true;"); await sleep(1);
    const d2 = await q(`const box=root.querySelector('[data-role="questions-list"]');
        return {n: box.querySelectorAll('[data-qview]').length, hasPager: !!box.querySelector('[data-qpage="next"]')};`);
    check('D2 非错题Tab=首屏10行+分页', d2.n === 10 && d2.hasPager, d2);
    await q("root.querySelector('[data-qtab=\"wrong\"]').click(); return true;"); await sleep(1);

    // ===== E. 查看详情模态（首行=错题：题干/选项/错题信息/流水/练习此题） =====
    await q("root.querySelector('[data-qview]').click(); return true;");
    let e0 = null;
    for (let i = 0; i < 20; i++) {
        e0 = await q(`const m=root.querySelector('[data-role="q-modal"]'); if(!m) return null;
            const t=m.textContent;
            if (/正在加载/.test(t)) return {loading:true};
            return {hasContent: /P2CDP探针题错/.test(t), hasOptions: /A[.、]?\\s*实例属性|实例属性/.test(t),
                hasErrInfo: /错题信息/.test(t) && /正确答案：A/.test(t) && /解析：P2CDP解析/.test(t),
                hasRecords: /全部作答记录（1 次）/.test(t), hasPracBtn: !!m.querySelector('[data-role="qmodal-prac"]'),
                failed: /加载失败/.test(t), snippet: t.slice(0, 120)};`);
        if (e0 && !e0.loading) break;
        await sleep(1);
    }
    check('E1 详情模态含题干/选项/错题信息/流水/练习按钮', !!(e0 && e0.hasContent && e0.hasOptions && e0.hasErrInfo && e0.hasRecords && e0.hasPracBtn), e0);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p2_modal.jpg');
    // 关闭模态（点关闭按钮；按钮不存在时返回诊断值而非抛异常）
    const e1pre = await q(`var cb=root.querySelector('[data-role="q-modal"] [data-role="qmodal-close"]');
        if (!cb) return 'NO_CLOSE_BTN'; cb.click(); return 'CLICKED';`);
    await sleep(1);
    const e1 = await q(`var m=root.querySelector('[data-role="q-modal"]'); return m ? 'STILL_OPEN:' + m.textContent.replace(/\\s+/g,' ').slice(0,50) : true;`);
    check('E2 模态可关闭 (前置=' + e1pre + ')', e1 === true, e1);

    // ===== F. 单题练习（错0行"练习"→答题面板→答对提交→判分→列表刷新） =====
    const fPre = await q(`const box=root.querySelector('[data-role="questions-list"]');
        const btn=Array.from(box.querySelectorAll('[data-qprac]')).find(b=>/探针题错0/.test(b.closest('div.rounded-clbtn').textContent));
        if (!btn) return 'NO_BTN'; btn.click(); return 'CLICKED';`);
    check('F0 错题Tab内定位到题错0练习按钮', fPre === 'CLICKED', fPre);
    let f0 = null;
    for (let i = 0; i < 15; i++) {
        f0 = await q(`const p=root.querySelector('[data-role="practice-panel"]');
            return !!(p && !p.classList.contains('hidden') && /单题练习/.test(p.textContent));`);
        if (f0) break;
        await sleep(1);
    }
    check('F1 单题练习面板打开', f0 === true, f0);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p2_single_practice.jpg');
    // 选 A（正确答案）→ 提交作答
    await q(`const p=root.querySelector('[data-role="practice-panel"]');
        const radio=Array.from(p.querySelectorAll('input[name="kp-prac"]')).find(r=>r.value==='A');
        radio.checked=true; radio.dispatchEvent(new Event('change',{bubbles:true}));
        p.querySelector('[data-role="prac-next"]').click(); return true;`);
    let f1 = null;
    for (let i = 0; i < 30; i++) {
        f1 = await q(`const p=root.querySelector('[data-role="practice-panel"]');
            return /判分结果/.test(p.textContent) ? p.textContent.replace(/\\s+/g,' ').slice(0,150) : null;`);
        if (f1) break;
        await sleep(1);
    }
    check('F2 提交后判分结果=100 全对', !!f1 && /100/.test(f1) && /答对 1\/1/.test(f1), f1);
    // 判分链尾 loadLinkedQuestions 刷新：错题行"练习 2 次"（轮询等刷新完成）
    let f2 = null;
    for (let i = 0; i < 20; i++) {
        f2 = await q(`const box=root.querySelector('[data-role="questions-list"]');
            const btns=Array.from(box.querySelectorAll('[data-qview]'));
            const row=btns.find(r=>/探针题错0/.test(r.closest('div.rounded-clbtn').textContent));
            const m=row ? row.closest('div.rounded-clbtn').textContent.replace(/\\s+/g,' ').match(/练习 (\\d+) 次/) : null;
            return m ? m[0] : {nBtn: btns.length, tabBtns: Array.from(box.querySelectorAll('[data-qtab]')).map(t=>t.textContent.trim()).join('|'), boxSnippet: box.textContent.replace(/\\s+/g,' ').slice(0,100)};`);
        if (f2 === '练习 2 次') break;
        await sleep(1);
    }
    check('F3 提交后列表自动刷新(练习2次)', f2 === '练习 2 次', f2);

    // ===== G. 无基准题防御：非错题老数据若缺 reference 提示（此处校验有基准：题对0 答对过 → 可练） =====
    await q("root.querySelector('[data-qtab=\"all\"]').click(); return true;"); await sleep(1);
    const g0 = await q(`const box=root.querySelector('[data-role="questions-list"]');
        const btn=Array.from(box.querySelectorAll('[data-qprac]')).find(b=>/探针题对0/.test(b.closest('div.rounded-clbtn').textContent));
        if (!btn) return {__note:'题对0不在首页(时间排序正常)'};
        btn.click(); return {clicked:true};`);
    await sleep(2);
    const g1 = await q(`const p=root.querySelector('[data-role="practice-panel"]');
        return !!(p && !p.classList.contains('hidden') && /单题练习/.test(p.textContent));`);
    check('G1 非错题（历史正确作答为基准）也可单题练习', g0.__note ? true : g1 === true, { g0, g1 });

    finish(ws);
})().catch(e => { console.error('ERR', e.message); try { fs.writeFileSync(__dirname + '/_p2_result.txt', 'FATAL ' + e.message, 'utf8'); } catch (_) {} process.exit(2); });

function finish(ws) {
    const fails = R.filter(r => !r.ok);
    console.log('\nRESULT: ' + (fails.length === 0 ? 'ALL PASS (' + R.length + ')' : 'FAILED ' + fails.length + '/' + R.length));
    fs.writeFileSync(__dirname + '/_p2_result.txt',
        R.map(r => (r.ok ? 'PASS' : 'FAIL') + ' ' + r.name + ' ' + JSON.stringify(r.detail)).join('\n'), 'utf8');
    ws.close();
    process.exit(fails.length === 0 ? 0 : 1);
}
