// Vditor 描述编辑器验收断言（CDP）：编辑/预览切换、粘贴截图入库、保存数据干净、摘取带图片
// 数据保护：测前备份 pid=1152 描述原值，测后 PUT 还原；截图上传走真实 /api/vault/screenshot（文件留在 截图/ 目录，属正常资产）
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
                    else if (m.result && m.result.exceptionDetails) reject(new Error('page-err: ' + JSON.stringify(m.result.exceptionDetails).slice(0, 400)));
                    else resolve(m.result && m.result.result ? m.result.result.value : undefined);
                }
            };
            ws.on('message', h);
            ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: awaitP } }));
        });
    };
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));
const R = [];
function check(name, ok, detail) {
    R.push({ name, ok: !!ok, detail });
    console.log((ok ? 'PASS' : 'FAIL') + '  ' + name + (detail !== undefined ? '  [' + JSON.stringify(detail).slice(0, 300) + ']' : ''));
}
async function until(ev, expr, timeout) { // 轮询表达式直到 truthy
    const t0 = Date.now();
    for (;;) {
        let v = null;
        try { v = await ev(expr); } catch (e) { /* 表达式瞬时失败继续轮询 */ }
        if (v) return v;
        if (Date.now() - t0 > timeout * 1000) return false;
        await sleep(1);
    }
}
// 取一个真实有效的 PNG 作粘贴源（项目里最小的 png，保证水合后 naturalWidth>0）
const pngs = fs.readdirSync('e:/LLM/LectureLearnLoop/design/walkthrough').filter(f => f.endsWith('.png'))
    .map(f => ({ f, s: fs.statSync('e:/LLM/LectureLearnLoop/design/walkthrough/' + f).size }))
    .sort((a, b) => a.s - b.s);
const PNG_B64 = fs.readFileSync('e:/LLM/LectureLearnLoop/design/walkthrough/' + pngs[0].f).toString('base64');

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);

    await ev("location.reload(); 'ok'", false);
    await sleep(3);
    for (let i = 0; i < 30; i++) {
        if ((await ev("document.readyState === 'complete' && typeof window.handleMenuClick === 'function'")) === true) break;
        await sleep(1);
    }
    await ev("localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); 'go'", false);
    const onPage = await until(ev, "!!document.querySelector('[data-role=\"desc-text\"]') && !!document.querySelector('[data-role=\"desc-edit-btn\"]')", 30);
    check('N1 已进入知识点落地页', onPage);

    // 备份描述原值（测后还原，不污染用户数据）
    const bak = await ev(`(async function(){
        var r = await fetch('/api/knowledge/points/1152/detail', {headers:{'Authorization':'Bearer '+window.llGetToken()}});
        var j = await r.json();
        var det = (j && j.data && (j.data.detail || j.data)) || j || {};
        return {desc: det.description || '', keys: Object.keys(det).slice(0, 30)};
    })()`);
    check('N2 已备份原描述', bak && typeof bak.desc === 'string', { len: bak && bak.desc.length });
    const imgs0 = await ev(`document.querySelectorAll('[data-role="desc-text"] img').length`);

    // A1: Vditor 已加载
    check('A1 window.Vditor 存在', (await ev("typeof window.Vditor !== 'undefined'")) === true);

    // A2: 点「编辑描述」→ 编辑器挂载且 ready（getValue 可用）
    await ev("document.querySelector('[data-role=\"desc-edit-btn\"]').click(); 'ok'", false);
    const mounted = await until(ev, `(function(){var m=document.querySelector('[data-role="desc-editor"]'); return m && m.__vd && (function(){try{m.__vd.getValue();return true}catch(e){return false}}());})()`, 30);
    check('A2 Vditor 实例挂载且可读', !!mounted);

    // A3: 模拟粘贴 PNG → 上传端点 → insertMD
    // 注：合成 DataTransfer 的 .files 在 CDP 上下文不填充（_vd_dbg2 实测 filesLen=0），改用 defineProperty 伪装 clipboardData
    await ev(`(function(){
        var b64=${JSON.stringify(PNG_B64)};
        var bin=atob(b64); var arr=new Uint8Array(bin.length);
        for(var i=0;i<bin.length;i++)arr[i]=bin.charCodeAt(i);
        var file=new File([arr],'shot.png',{type:'image/png'});
        var ed=document.querySelector('[data-role="desc-editor"] .vditor-ir .vditor-reset') || document.querySelector('[data-role="desc-editor"] [contenteditable]');
        var ce=new ClipboardEvent('paste',{bubbles:true,cancelable:true});
        Object.defineProperty(ce,'clipboardData',{value:{files:[file], types:['Files'], getData:function(){return '';}, setData:function(){}}});
        ed.dispatchEvent(ce);
        return !!ed;
    })()`, false);
    const pasted = await until(ev, `(function(){var v=document.querySelector('[data-role="desc-editor"]').__vd.getValue(); return v.indexOf('desc_')>=0 ? v : false;})()`, 20);
    check('A3 粘贴截图→自动上传并插入 MD 引用', !!pasted, pasted && String(pasted).slice(-80));

    // A4: 编辑器内该图片已水合成 base64 且真实可显示
    const hyd = await until(ev, `(function(){var im=document.querySelector('[data-role="desc-editor"] img'); return im && im.src.indexOf('data:image')===0 && im.naturalWidth>0;})()`, 15);
    check('A4 编辑器内图片水合显示', !!hyd);

    // A5: 保存 → 展示区 MD 渲染出图；后端存的值是引用而非 base64
    await ev("document.querySelector('[data-desc=\"save\"]').click(); 'ok'", false);
    const saved = await until(ev, `(function(){var im=document.querySelector('[data-role="desc-text"] img'); return im && im.naturalWidth>0;})()`, 20);
    check('A5 保存后展示区渲染描述内图片', !!saved);
    const clean = await ev(`(async function(){
        var r = await fetch('/api/knowledge/points/1152/detail', {headers:{'Authorization':'Bearer '+window.llGetToken()}});
        var j = await r.json();
        var det = (j && j.data && (j.data.detail || j.data)) || j || {};
        var d = det.description || '';
        return {hasRef: d.indexOf('desc_')>=0, leak: d.indexOf('data:image')>=0, len: d.length};
    })()`);
    check('A6 入库内容=图片引用且无 base64 泄漏', clean && clean.hasRef && !clean.leak, clean);

    // A6b: 预览/返回编辑切换；M1 修复核查（返回后编辑器图片仍显示，不是破图）
    await ev("document.querySelector('[data-desc=\"preview\"]').click(); 'ok'", false);
    const pvOk = await until(ev, `(function(){var p=document.querySelector('[data-role="desc-preview"]'); return p && !p.classList.contains('hidden') && p.querySelector('img') && p.querySelector('img').naturalWidth>0;})()`, 15);
    check('A7 预览切换：渲染 MD 含图片', !!pvOk);
    await ev("document.querySelector('[data-desc=\"preview\"]').click(); 'ok'", false); // 返回编辑
    const backOk = await until(ev, `(function(){
        var m=document.querySelector('[data-role="desc-editor"]');
        var im=m.querySelector('img');
        var v=m.__vd.getValue();
        return im && im.src.indexOf('data:image')===0 && im.naturalWidth>0 && v.indexOf('desc_')>=0 && v.indexOf('data:image')<0;
    })()`, 15);
    check('A8 返回编辑无破图(评审M1修复)且MD仍是引用', !!backOk);

    // A9: 去笔记浏览视图，框选一张图片本体 → 悬浮「加入知识点描述」→ 摘取带图片
    await ev("document.querySelector('[data-desc=\"cancel\"]').click(); var c=document.querySelector('[data-note-open]'); c && c.click(); 'ok'", false);
    const inNb = await until(ev, `!!document.querySelector('[data-role="nb-md"] img[data-nb-src]')`, 30);
    check('A9a 笔记视图已加载且图片带 data-nb-src', !!inNb);
    await ev(`(function(){
        var im=document.querySelector('[data-role="nb-md"] img[data-nb-src]');
        var r=document.createRange(); r.selectNode(im);
        var sel=getSelection(); sel.removeAllRanges(); sel.addRange(r);
        document.querySelector('[data-role="nb-md"]').dispatchEvent(new MouseEvent('mouseup',{bubbles:true}));
        return im.getAttribute('data-nb-src').slice(-30);
    })()`);
    const pickShown = await until(ev, `!!document.querySelector('[data-role="note-pick-btn"]')`, 10);
    check('A9b 纯图片选区也出现摘取按钮', !!pickShown);
    await ev("document.querySelector('[data-role=\"note-pick-btn\"]').click(); 'ok'", false);
    // 摘取发生在笔记视图，提示走 nb-pick-hint 反馈槽（兼容 act-hint/desc-hint 旧口径）
    const picked = await until(ev, `(function(){var t=document.querySelector('[data-role="nb-pick-hint"]')||document.querySelector('[data-role="act-hint"]')||document.querySelector('[data-role="desc-hint"]'); return t && t.textContent.indexOf('已把选段')>=0;})()`, 20);
    check('A9c 摘取成功（含图片走 PUT 通道）', !!picked);
    await ev(`(function(){var bs=[].slice.call(document.querySelectorAll('button')); var b=bs.find(function(x){return x.textContent.indexOf('返回知识点')>=0}); b && b.click(); return !!b;})()`);
    const imgGrow = await until(ev, `document.querySelectorAll('[data-role="desc-text"] img').length > ${imgs0}`, 25);
    check('A9d 回落地页后描述新增图片并渲染', !!imgGrow, { before: imgs0, after: await ev(`document.querySelectorAll('[data-role="desc-text"] img').length`) });

    // E1: 截图存证（展示区含两张渲染图片的落地页）
    await new Promise(res => setTimeout(res, 1500));
    const CDP = { id: ++mid, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 80 } };
    for (let tries = 0; tries < 3; tries++) {
        const shot = await new Promise((res) => {
            const h = (buf) => { const m = JSON.parse(buf.toString()); if (m.id === CDP.id) { ws.removeListener('message', h); res(m.result && m.result.data); } };
            ws.on('message', h); ws.send(JSON.stringify(CDP));
            setTimeout(() => res(null), 60000);
        });
        if (shot) { fs.writeFileSync('e:/LLM/LectureLearnLoop/design/walkthrough/vd_editor_view.jpeg', Buffer.from(shot, 'base64')); check('E1 截图已存 vd_editor_view.jpeg', true); break; }
        if (tries === 2) check('E1 截图失败(重试3次)', false);
    }

    // 还原描述（无论断言成败）
    const restore = await ev(`(async function(){
        var r = await fetch('/api/knowledge/points/1152/description', {method:'PUT',
            headers:{'Authorization':'Bearer '+window.llGetToken(),'Content-Type':'application/json'},
            body: JSON.stringify({description: ${JSON.stringify(bak.desc)}})});
        var j = await r.json();
        return j && (j.success === true || (j.data && j.data.success === true));
    })()`);
    check('Z1 描述已还原为测试前原值', !!restore);

    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_vd_editor_result.json', JSON.stringify({ checks: R, png: pngs[0] }, null, 2));
    ws.close();
    process.exit(R.every(r => r.ok) ? 0 : 1);
})().catch(e => {
    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_vd_editor_result.json', JSON.stringify({ fatal: String(e.stack || e), checks: R }, null, 2));
    process.exit(2);
});
