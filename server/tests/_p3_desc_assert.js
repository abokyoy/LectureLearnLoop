// P3 描述编辑四方式断言：手动保存(真实PUT) / 笔记摘取(真实extract) / generate+polish交互状态机(fake fetch防真耗积分) / 恢复原描述
// 数据前提：桌面用户 uid=5b22ff93dcc5，pid=1152 '特征'（有1篇真实关联笔记，原文含"特征"段落）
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
const hint = () => q(`var el=root.querySelector('[data-role="desc-hint"]'); return el?el.textContent.replace(/\\s+/g,' '):'';`);

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    ev = makeEval(ws);

    // ===== A. 旗标直达落地页，读原描述 =====
    await ev("window.stop(); null", false);
    await ev("location.href='http://127.0.0.1:6001/'; 'ok'", false);
    for (let i = 0; i < 30; i++) { if (await ev("typeof window.handleMenuClick === 'function'")) break; await sleep(1); }
    await ev("localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); 'go'", false);
    let a0 = null;
    for (let i = 0; i < 30; i++) {
        a0 = await q(`var b=root.querySelector('[data-role="desc-edit-btn"]'); return b?'READY':null;`);
        if (a0 === 'READY') break;
        await sleep(1);
    }
    check('A1 落地页渲染出编辑描述入口', a0 === 'READY', a0);
    const origDesc = await q(`var t=root.querySelector('[data-role="desc-text"]'); return t?t.textContent:'';`);
    check('A2 原描述非空(诊断用)', typeof origDesc === 'string' && origDesc.length > 0, (origDesc || '').slice(0, 60));

    // ===== B. 展开面板：textarea 预填原描述 =====
    await q(`root.querySelector('[data-role="desc-edit-btn"]').click(); return true;`);
    await sleep(1);
    const b1 = await q(`var p=root.querySelector('[data-role="desc-edit-panel"]');
        var ta=root.querySelector('[data-role="desc-input"]');
        return {open: !p.classList.contains('hidden'), prefilled: ta.value === ${JSON.stringify(origDesc)}, nBtns: p.querySelectorAll('[data-desc]').length};`);
    check('B1 面板展开+四按钮+预填原描述', b1.open && b1.prefilled && b1.nBtns === 5, b1);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p3_panel.jpg');

    // ===== C. 手动输入 → 保存（真实 PUT）→ desc-text 同步 =====
    const cPre = JSON.stringify(origDesc + ' P3CDP手动核验句。');
    await q(`var ta=root.querySelector('[data-role="desc-input"]'); ta.value = ${cPre}; root.querySelector('[data-desc="save"]').click(); return true;`);
    let c0 = null;
    for (let i = 0; i < 15; i++) {
        c0 = await hint();
        if (c0 && !/正在保存/.test(c0)) break;
        await sleep(1);
    }
    const c1 = await q(`var t=root.querySelector('[data-role="desc-text"]'); return /P3CDP手动核验句/.test(t.textContent);`);
    check('C1 手动保存 hint=已保存', c0 === '已保存', c0);
    check('C2 展示行同步含新句', c1 === true, c1);

    // ===== D. 从关联笔记摘取（真实 extract，追加不覆盖） =====
    const beforeLen = await q(`var ta=root.querySelector('[data-role="desc-input"]'); return ta.value.length;`);
    await q(`root.querySelector('[data-desc="extract"]').click(); return true;`);
    let d0 = null;
    for (let i = 0; i < 20; i++) {
        d0 = await hint();
        if (d0 && /摘取|未找到|失败/.test(d0) && !/正在/.test(d0)) break;
        await sleep(1);
    }
    const d1 = await q(`var ta=root.querySelector('[data-role="desc-input"]');
        return {len: ta.value.length, keeps: ta.value.indexOf('P3CDP手动核验句') >= 0, added: ta.value.length > ${beforeLen}};`);
    check('D1 extract 提示摘取成功(或无命中如实报错)', typeof d0 === 'string' && d0.length > 0 && !/正在/.test(d0), d0);
    check('D2 extract 追加且不覆盖已有内容', /摘取/.test(d0) ? (d1.keeps && d1.added) : d1.keeps, d1);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p3_extract.jpg');

    // ===== E. generate/polish 交互状态机（hook fetch，不打真 LLM 不耗积分） =====
    await ev(`window.__p3orig = window.fetch; window.__p3pend = []; window.__p3confirmVal = true;
        window.confirm = function(m){ window.__p3lastConfirm = m; return window.__p3confirmVal !== false; };
        window.fetch = function(url, opt){
            if (String(url).indexOf('description-assist') >= 0) {
                return new Promise(function(res){ window.__p3pend.push({url: String(url), body: opt && opt.body, resolve: res}); });
            }
            return window.__p3orig.apply(window, arguments);
        }; 'hooked'`, false);
    // E1 polish：confirm=true → 替换
    await q(`var ta=root.querySelector('[data-role="desc-input"]'); ta.value='P3基底文本';
        root.querySelector('[data-desc="polish"]').click(); return true;`);
    await sleep(1);
    const e1pending = await q(`var p=root.querySelector('[data-role="desc-edit-panel"]');
        return {pend: window.__p3pend.length, saveDis: p.querySelector('[data-desc="save"]').disabled,
            genDis: p.querySelector('[data-desc="generate"]').disabled, cancelDis: p.querySelector('[data-desc="cancel"]').disabled};`);
    check('E1a 请求发出且处理中禁用其它动作按钮', e1pending.pend === 1 && e1pending.saveDis && e1pending.genDis && !e1pending.cancelDis, e1pending);
    const e1hint = await hint();
    check('E1b 处理中提示', /AI 处理中/.test(e1hint), e1hint);
    await ev(`window.__p3pend[0].resolve({json:function(){return Promise.resolve({success:true,data:{success:true,text:'P3整理FAKE',llm:true}});}}); 'res'`, false);
    let e1c = null;
    for (let i = 0; i < 10; i++) {
        e1c = await q(`var ta=root.querySelector('[data-role="desc-input"]');
            return {v: ta.value, confirmTxt: String(window.__p3lastConfirm||'')};`);
        if (e1c.v === 'P3整理FAKE') break;
        await sleep(1);
    }
    check('E1c confirm(替换)后 ta=整理结果', e1c.v === 'P3整理FAKE' && /替换编辑框当前内容/.test(e1c.confirmTxt), e1c);

    // E2 generate：confirm=false → 追加到末尾
    await ev("window.__p3confirmVal = false; 'ok'", false);
    await q(`var ta=root.querySelector('[data-role="desc-input"]'); ta.value='P3前半段';
        root.querySelector('[data-desc="generate"]').click(); return true;`);
    await sleep(1);
    await ev(`window.__p3pend[1].resolve({json:function(){return Promise.resolve({success:true,data:{success:true,text:'P3生成FAKE',llm:true}});}}); 'res'`, false);
    let e2v = null;
    for (let i = 0; i < 10; i++) {
        e2v = await q(`return root.querySelector('[data-role="desc-input"]').value;`);
        if (e2v === 'P3前半段\n\nP3生成FAKE') break;
        await sleep(1);
    }
    const e2h = await hint();
    check('E2 generate 取消替换→追加到末尾', e2v === 'P3前半段\n\nP3生成FAKE' && /已追加到末尾/.test(e2h), { e2v, e2h });

    // E3 积分不足文案
    await q(`root.querySelector('[data-desc="polish"]').click(); return true;`);
    await sleep(1);
    await ev(`window.__p3pend[2].resolve({json:function(){return Promise.resolve({success:true,data:{success:false,credits_insufficient:true,error:'积分不足'}});}}); 'res'`, false);
    let e3h = null;
    for (let i = 0; i < 10; i++) {
        e3h = await hint();
        if (/积分不足/.test(e3h)) break;
        await sleep(1);
    }
    check('E3 积分不足转文案展示', /积分不足/.test(e3h), e3h);
    // 按钮恢复可用
    const e4 = await q(`var p=root.querySelector('[data-desc="save"]'); return !p.disabled;`);
    check('E4 完成/失败后按钮恢复', e4 === true, e4);
    await ev(`window.fetch = window.__p3orig;
        (function(){var d=Object.getOwnPropertyDescriptor(window,'confirm'); delete window.confirm;})(); 'unhooked'`, false);

    // ===== F. 恢复原描述（真实 PUT）+ 收起面板 =====
    await q(`var ta=root.querySelector('[data-role="desc-input"]'); ta.value = ${JSON.stringify(origDesc)};
        root.querySelector('[data-desc="save"]').click(); return true;`);
    let f0 = null;
    for (let i = 0; i < 15; i++) {
        f0 = await hint();
        if (f0 === '已保存') break;
        await sleep(1);
    }
    const f1 = await q(`var t=root.querySelector('[data-role="desc-text"]'); return t.textContent === ${JSON.stringify(origDesc)};`);
    check('F1 原描述已恢复(数据还原)', f0 === '已保存' && f1 === true, { f0, f1 });
    await q(`root.querySelector('[data-desc="cancel"]').click(); return true;`);
    await sleep(1);
    const f2 = await q(`return root.querySelector('[data-role="desc-edit-panel"]').classList.contains('hidden');`);
    check('F2 收起按钮隐藏面板', f2 === true, f2);

    finish(ws);
})().catch(e => { console.error('ERR', e.message); try { fs.writeFileSync(__dirname + '/_p3_result.txt', 'FATAL ' + e.message, 'utf8'); } catch (_) {} process.exit(2); });

function finish(ws) {
    const fails = R.filter(r => !r.ok);
    console.log('\nRESULT: ' + (fails.length === 0 ? 'ALL PASS (' + R.length + ')' : 'FAILED ' + fails.length + '/' + R.length));
    fs.writeFileSync(__dirname + '/_p3_result.txt',
        R.map(r => (r.ok ? 'PASS' : 'FAIL') + ' ' + r.name + ' ' + JSON.stringify(r.detail)).join('\n'), 'utf8');
    ws.close();
    process.exit(fails.length === 0 ? 0 : 1);
}
