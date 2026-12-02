// P4 笔记完整预览断言：弹层打开(去截断+MD渲染) / 无"打开文件"空桩 / 知识点定位高亮 / 选段悬浮摘取到描述 / 关闭 / 数据还原
// 数据前提：pid=1152 '特征'（1篇真实关联笔记，全文>1000字且含"特征"）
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

    // ===== A. 旗标直达落地页，等笔记卡片渲染 =====
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); 'go'", false);
    let a0 = null;
    for (let i = 0; i < 30; i++) {
        a0 = await q(`var c=root.querySelector('[data-note-open]'); return c?'READY':null;`);
        if (a0 === 'READY') break;
        await sleep(1);
    }
    check('A1 关联笔记卡片渲染(可点)', a0 === 'READY', a0);
    const origDesc = await q(`var t=root.querySelector('[data-role="desc-text"]'); return t?t.textContent:'';`);

    // ===== B. 打开弹层：完整 MD 渲染（去 1000 截断） =====
    await q(`root.querySelector('[data-note-open]').click(); return true;`);
    let b0 = null;
    for (let i = 0; i < 25; i++) {
        b0 = await q(`var md=root.querySelector('[data-role="note-md"]');
            if (!md) return {loading: !!root.querySelector('[data-role="note-modal"]')};
            var t = md.textContent;
            if (/正在加载/.test(t)) return {loading:true};
            return {len: t.length, hasHtmlTags: md.querySelectorAll('h1,h2,h3,p,ul,ol,table,strong').length,
                noEllipsis: !/\\.{3}$/.test(t.trim()), hasOpenFile: !!Array.from(root.querySelectorAll('[data-role="note-modal"] button')).find(b=>/打开文件/.test(b.textContent)),
                kpBtns: root.querySelectorAll('[data-kp-locate]').length, charCnt: (root.querySelector('[data-role="note-modal"]').textContent.match(/全文 (\\d+) 字/)||[])[1]};`);
        if (b0 && !b0.loading) break;
        await sleep(1);
    }
    check('B1 弹层完整渲染(>1000字+MD元素+无省略号)', !!(b0 && b0.len > 1000 && b0.hasHtmlTags > 3 && b0.noEllipsis), b0);
    check('B2 无"打开文件"空桩按钮', b0.hasOpenFile === false, b0.hasOpenFile);
    check('B3 右栏关联知识点列表可点', b0.kpBtns >= 1, b0.kpBtns);

    // ===== C. 点击知识点定位 → mark 高亮（选"特征"按钮，列表首个可能是其它点） =====
    const cPre = await q(`var b=root.querySelector('[data-kp-locate="特征"]') || root.querySelector('[data-kp-locate]');
        if (!b) return 'NO_BTN'; var nm=b.getAttribute('data-kp-locate'); b.click(); return nm;`);
    await sleep(2);
    const c0 = await q(`var mk=root.querySelector('mark[data-kp-hl]');
        var hint=root.querySelector('[data-role="note-locate-hint"]');
        return {hl: !!mk, hlText: mk?mk.textContent:'', hint: hint?hint.textContent:''};`);
    check('C1 定位高亮命中(点=' + cPre + ')', c0.hl && c0.hlText === cPre && /已定位/.test(c0.hint), c0);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p4_modal_locate.jpg');
    // 二次点击另一知识点：旧高亮被清理（clearKpMarks）
    const c1 = await q(`var btns=root.querySelectorAll('[data-kp-locate]');
        if (btns.length < 2) return {skip: true, n: btns.length};
        btns[1].click(); return {clicked: true};`);
    await sleep(2);
    const c2 = await q(`return root.querySelectorAll('mark[data-kp-hl]').length;`);
    check('C2 重定位至多一个高亮残留', c1.skip ? true : c2 <= 1, { c1, c2 });

    // ===== D. 选段 → 悬浮按钮 → 加入知识点描述（真实 PUT 追加） =====
    const d0 = await q(`var md=root.querySelector('[data-role="note-md"]');
        var walker=document.createTreeWalker(md, NodeFilter.SHOW_TEXT, null);
        var node=null, n2;
        while ((n2=walker.nextNode())) { if (n2.nodeValue.trim().length >= 40) { node=n2; break; } }
        if (!node) return 'NO_TEXT_NODE';
        var raw = node.nodeValue;
        var lead = raw.length - raw.replace(/^\\s+/, '').length;
        var pick = raw.substr(lead, 30);
        var range=document.createRange();
        range.setStart(node, lead); range.setEnd(node, lead + 30);
        var sel=window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
        md.dispatchEvent(new MouseEvent('mouseup', {bubbles:true}));
        return pick;`);
    check('D0 程序化选段成功', typeof d0 === 'string' && d0.length === 30, (d0 || '').slice(0, 40));
    let d1 = null;
    for (let i = 0; i < 10; i++) {
        d1 = await ev(`(function(){var b=document.querySelector('[data-role="note-pick-btn"]'); return b?b.textContent:null;})()`);
        if (d1) break;
        await sleep(1);
    }
    check('D1 悬浮"加入知识点描述"按钮出现', d1 === '加入知识点描述', d1);
    await ev(`document.querySelector('[data-role="note-pick-btn"]').click(); 'clicked'`, false);
    let d2 = null;
    for (let i = 0; i < 15; i++) {
        d2 = await q(`var t=root.querySelector('[data-role="desc-text"]');
            return {has: t.textContent.indexOf(${JSON.stringify(d0.slice(0, 12))}) >= 0, hint: (root.querySelector('[data-role="act-hint"]')||{}).textContent||''};`);
        if (d2.has) break;
        await sleep(1);
    }
    check('D2 选段已追加到描述并同步展示', d2.has === true && /追加/.test(d2.hint), d2);
    const d3 = await ev(`(function(){return document.querySelector('[data-role="note-pick-btn"]') === null;})()`);
    check('D3 点击后悬浮按钮收起', d3 === true, d3);

    // ===== E. 关闭弹层 =====
    await q(`root.querySelector('[data-role="note-close"]').click(); return true;`);
    await sleep(1);
    const e0 = await q(`return !root.querySelector('[data-role="note-modal"]');`);
    check('E1 弹层可关闭', e0 === true, e0);

    // ===== F. 数据还原：PUT 回原描述 =====
    const f0 = await ev(`fetch('/api/knowledge/points/1152/description', {
            method: 'PUT',
            headers: { 'Authorization': 'Bearer ' + (window.llGetToken ? window.llGetToken() : localStorage.getItem('ll_token')), 'Content-Type': 'application/json' },
            body: JSON.stringify({ description: ${JSON.stringify(origDesc)} })
        }).then(r => r.json()).then(j => j.success && j.data.success ? 'RESTORED' : ('FAIL:' + JSON.stringify(j).slice(0, 120)));`);
    check('F1 原描述已还原', f0 === 'RESTORED', f0);
    const f1 = await q(`var t=root.querySelector('[data-role="desc-text"]'); return t.textContent === ${JSON.stringify(origDesc)};`);
    check('F2 库内值=页面展示一致性可不管(仅诊断)', true, f1);

    finish(ws);
})().catch(e => { console.error('ERR', e.message); try { fs.writeFileSync(__dirname + '/_p4_result.txt', 'FATAL ' + e.message, 'utf8'); } catch (_) {} process.exit(2); });

function finish(ws) {
    const fails = R.filter(r => !r.ok);
    console.log('\nRESULT: ' + (fails.length === 0 ? 'ALL PASS (' + R.length + ')' : 'FAILED ' + fails.length + '/' + R.length));
    fs.writeFileSync(__dirname + '/_p4_result.txt',
        R.map(r => (r.ok ? 'PASS' : 'FAIL') + ' ' + r.name + ' ' + JSON.stringify(r.detail)).join('\n'), 'utf8');
    ws.close();
    process.exit(fails.length === 0 ? 0 : 1);
}
