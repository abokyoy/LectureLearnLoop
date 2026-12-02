// 笔记浏览视图（三栏页内视图）断言：卡片进入 → 三栏并排 + 高度生效 → MD 全文 → 知识点定位高亮 → 返回恢复落地页
// 数据前提：pid=1152 '特征'（1 篇真实关联笔记，全文>1000字且含"特征"）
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
    check('A1 落地页关联笔记卡片渲染', a0 === 'READY', a0);

    // ===== B. 点击进入三栏浏览视图 =====
    await q(`root.querySelector('[data-note-open]').click(); return 'clicked';`);
    let b1 = null;
    for (let i = 0; i < 20; i++) {
        b1 = await q(`var md=root.querySelector('[data-role="nb-md"]');var kp=root.querySelector('[data-role="nb-kps"]');var bk=root.querySelector('[data-role="nb-back"]');return (md&&kp&&bk)?'THREE':null;`);
        if (b1 === 'THREE') break;
        await sleep(1);
    }
    check('B1 三栏容器 + 返回按钮存在', b1 === 'THREE', b1);

    // B2 布局：左清单 / 中MD / 右知识点 并排（left 递增），且 MD 列宽度足够
    const b2 = await q(`
        var list=root.querySelector('[data-nb-open]');
        var md=root.querySelector('[data-role="nb-md"]');
        var kp=root.querySelector('[data-role="nb-kps"]');
        var rl=list.getBoundingClientRect(), rm=md.getBoundingClientRect(), rk=kp.getBoundingClientRect();
        return {listL:Math.round(rl.left), mdL:Math.round(rm.left), mdW:Math.round(rm.width), kpL:Math.round(rk.left), topGap:Math.round(Math.abs(rm.top-rk.top))};
    `);
    check('B2 三栏并排(left递增)且MD列宽>300', b2 && b2.listL < b2.mdL && b2.mdL < b2.kpL && b2.mdW > 300, b2);

    // B3 任意值高度类生效：MD 列高度应接近视口高-230（远超内容塌陷时的几十 px）
    const b3 = await q(`
        var md=root.querySelector('[data-role="nb-md"]');
        return {mdH:Math.round(md.getBoundingClientRect().height), vh:window.innerHeight};
    `);
    check('B3 高度类 h-[calc(100vh-230px)] 生效(>300px)', b3 && b3.mdH > 300, b3);

    // B4（用户反馈1）：浏览视图铺满全宽，不再挤在 1120px 版心
    const b4 = await q(`
        var mw = getComputedStyle(root).maxWidth;
        var md=root.querySelector('[data-role="nb-md"]');
        return {maxWidth:mw, mdW:Math.round(md.getBoundingClientRect().width), vw:window.innerWidth};
    `);
    check('B4 全宽生效(max-width:none 且 MD列宽>视口60%)', b4 && (b4.maxWidth === 'none' || b4.maxWidth === 'null') && b4.mdW > b4.vw * 0.6, b4);

    // ===== C. MD 全文加载完成（无截断标记文案消失，字数出现） =====
    let c1 = null;
    for (let i = 0; i < 20; i++) {
        c1 = await q(`
            var md=root.querySelector('[data-role="nb-md"]');
            var meta=root.querySelector('[data-role="nb-meta"]');
            if(!md||!meta)return null;
            if(/正在加载|加载失败/.test(md.textContent)&&md.textContent.length<100)return null;
            return {len:md.textContent.length, meta:meta.textContent};
        `);
        if (c1 && c1.len > 500) break;
        await sleep(1);
    }
    check('C1 MD 全文渲染(>500字)且字数meta写入', c1 && c1.len > 500 && /全文\s*\d+\s*字/.test(c1.meta || ''), c1);

    // ===== C2（用户反馈2）：笔记内相对路径图片走桥转 base64 显示 =====
    let c2 = null;
    for (let i = 0; i < 25; i++) {
        c2 = await q(`
            var imgs=Array.prototype.slice.call(root.querySelectorAll('[data-role="nb-md"] img'));
            if(!imgs.length)return {total:0, loaded:0, placeholder:0};
            var loaded=imgs.filter(function(im){return /^data:image.(png|jpe?g|gif|webp)/i.test(im.getAttribute('src')||'') && im.naturalWidth>0;}).length;
            var placeholder=imgs.filter(function(im){return /^data:image.svg/i.test(im.getAttribute('src')||'');}).length; // 占位图是 svg data url（前缀判定，避免 base64 正文误命中）
            return {total:imgs.length, loaded:loaded, placeholder:placeholder};
        `);
        if (c2 && c2.total > 0 && c2.loaded + c2.placeholder < c2.total) await sleep(1); // 等待异步 hydration
        if (c2 && c2.total > 0 && c2.placeholder === 0) break;
        await sleep(1);
    }
    check('C2 图片存在且 base64 加载成功(无残留占位)', c2 && c2.total > 0 && c2.loaded > 0 && c2.placeholder === 0, c2);

    // ===== D. 右列知识点 → 点击定位高亮 =====
    let d0 = null;
    for (let i = 0; i < 20; i++) {
        d0 = await q(`var b=root.querySelector('[data-kp-locate]');return b?b.getAttribute('data-kp-locate'):null;`);
        if (d0) break;
        await sleep(1);
    }
    check('D1 右列知识点按钮渲染', !!d0, d0);
    if (d0) {
        await q(`root.querySelector('[data-kp-locate]').click(); return 'ok';`);
        await sleep(1);
        const d2 = await q(`
            var ms=root.querySelectorAll('[data-role="nb-md"] mark[data-kp-hl]');
            var hint=root.querySelector('[data-role="nb-locate-hint"]');
            return {hlN:ms.length, hl:ms[0]?ms[0].textContent:null, hint:hint?hint.textContent:null};
        `);
        check('D2 点击定位出现高亮 mark + 计数提示', d2 && d2.hlN >= 1 && /已定位第 1 \/ \d+ 处/.test(d2.hint || ''), d2);

        // D3（用户反馈3）：同一知识点再点 → 循环跳到下一处（命中>1 时）
        const d3 = await q(`
            var btn=root.querySelector('[data-kp-locate]');
            btn.click();
            return new Promise(function(res){setTimeout(function(){
                var marks=root.querySelectorAll('[data-role="nb-md"] mark[data-kp-hl]');
                var active=root.querySelectorAll('[data-role="nb-md"] mark.nb-kp-hl-active');
                var hint=root.querySelector('[data-role="nb-locate-hint"]');
                var ai=Array.prototype.indexOf.call(marks, active[0]);
                res({total:marks.length, activeN:active.length, activeIdx:ai, hint:hint?hint.textContent:null});
            }, 800);});
        `);
        check('D3 再点循环：第2处激活且唯一', d3 && d3.total > 1 && d3.activeN === 1 && d3.activeIdx === 1 && /已定位第 2 \/ \d+ 处/.test(d3.hint || ''), d3);
    }

    // ===== E. 截图（三栏视图含高亮；大 DOM 下 CDP 截图偶发慢，重试 3 次） =====
    let e1ok = false, e1err = '';
    for (let i = 0; i < 3 && !e1ok; i++) {
        await sleep(2);
        try { await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/nb_browser_view.jpeg'); e1ok = true; }
        catch (e) { e1err = String(e.message); }
    }
    check('E1 三栏视图截图', e1ok, e1err || undefined);

    // ===== F. 返回知识点 → 恢复落地页 =====
    await q(`root.querySelector('[data-role="nb-back"]').click(); return 'ok';`);
    await sleep(2);
    const f1 = await q(`
        var nb=root.querySelector('[data-role="nb-md"]');
        var desc=root.querySelector('[data-role="desc-text"]');
        var card=root.querySelector('[data-note-open]');
        return {nbGone:!nb, desc:!!desc, card:!!card};
    `);
    check('F1 返回后落地页重建(浏览视图消失/描述/笔记卡片恢复)', f1 && f1.nbGone && f1.desc && f1.card, f1);

    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_nb_browser_result.json', JSON.stringify(R, null, 2));
    ws.close();
    process.exit(R.every(r => r.ok) ? 0 : 1);
})().catch(e => {
    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_nb_browser_result.json', JSON.stringify({ fatal: String(e.stack || e), checks: R }, null, 2));
    process.exit(2);
});
