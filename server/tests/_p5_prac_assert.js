// P5 CDP 断言：错题智能/手动练习 + 举一反三弹窗 + 错题编辑/删除（2026-10-08）
// 数据前提：_p5_seed.py seed 已注入 P5CDP 6 题干 8 错题行（pid=1152 uid=5b22ff93dcc5）
// 纪律：ev 裸表达式自包 IIFE；q() 已含 root+IIFE；正则 \\d/\\s；异步断言识别占位符轮询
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
// 行内按钮定位：button.parentElement.parentElement.parentElement = 行容器（rounded-clbtn），精确匹配防上溯过头
const q = (expr) => ev('(function(){const root=document.querySelector(\'[data-pm-page="knowledge_point"]\');if(!root)return {__err:"no page"};' + expr + '})()');
const LOCATE = (attr, key) =>
    `var bs=[].slice.call(root.querySelectorAll('[data-${attr}]'));` +
    `for(var i=0;i<bs.length;i++){var row=bs[i].parentElement&&bs[i].parentElement.parentElement&&bs[i].parentElement.parentElement.parentElement;` +
    `if(row&&row.innerText.indexOf('${key}')>=0){bs[i].click();return 'CLICK@'+i;}}return null;`;
async function until(label, fn, maxTry = 20) {
    for (let i = 0; i < maxTry; i++) {
        const v = await fn();
        if (v) return v;
        await sleep(1);
    }
    check(label + ' (轮询超时)', false, 'waited ' + maxTry + 's');
    return null;
}
// 行内按钮定位在各断言内联完成（while 上溯含题干文本的容器）

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.bringToFront' }));
    await sleep(1);
    ev = makeEval(ws);

    // ===== A. 旗标直达落地页，等关联题目区与 P5 头部按钮 =====
    await ev("window.stop(); null", false);
    await ev("(function(){location.href='http://127.0.0.1:6001/'; return 'ok';})()", false);
    for (let i = 0; i < 30; i++) { if (await ev("(function(){return typeof window.handleMenuClick === 'function';})()")) break; await sleep(1); }
    await ev("(function(){localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); return 'go';})()", false);
    // 工作台首屏统计接口可能阻塞 SPA 导航（旗标在加载态结束后被消费），最多等 150s；40s 补发一次旗标
    let a0 = null;
    for (let i = 0; i < 75 && !a0; i++) {
        a0 = await q(`return root?'ROOT':null;`);
        if (!a0) { await sleep(2); if (i === 20) await ev("(function(){localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); return 1;})()", false); }
    }
    check('A0 落地页容器出现', a0 === 'ROOT', a0);
    const a1 = await until('A1 头部两按钮存在(错题练习/举一反三)', () => q(
        `var e=root.querySelector('[data-act="errprac"]');var a=root.querySelector('[data-act="analogy"]');` +
        `return (e&&a&&!e.disabled&&a.innerText.indexOf('举一反三')>=0&&e.innerText.indexOf('错题练习')>=0)?'READY':null;`), 30);
    if (a1 !== 'READY') console.log('INFO 页面诊断: ' + JSON.stringify(await ev("(function(){return document.title+'|'+location.pathname+'|'+(document.body.innerText||'').slice(0,120);})()")));
    check('A1 头部两按钮存在(错题练习/举一反三)', a1 === 'READY', a1);
    await until('A2 关联题目列表渲染(P5CDP题行)', () => q(`return root.querySelector('[data-qedit]')?'READY':null;`));
    const a3 = await q(`var rows=[].slice.call(root.querySelectorAll('[data-qdel]'));return rows.length;`);
    check('A3 错题行带删除按钮(聚合6题全为错题)', a3 === 6, a3);
    const a4 = await q(`var nonEdit=[].slice.call(root.querySelectorAll('[data-qprac]'));var withEdit=[].slice.call(root.querySelectorAll('[data-qedit]'));return nonEdit.length===withEdit.length;`);
    check('A4 编辑按钮与练习按钮行数一致', a4 === true, a4);

    // ===== B. 错题练习弹窗 · 智能 tab =====
    await q(`var b=root.querySelector('[data-act="errprac"]');b.click();return 1;`);
    const b0 = await until('B0 错题弹窗出现', () => q(`var m=root.querySelector('[data-role="ch-modal"]');return m?'M':null;`));
    check('B0 弹窗渲染', b0 === 'M', b0);
    const b1 = await until('B1 智能tab题量按钮加载', () => q(
        `var m=root.querySelector('[data-role="ch-modal"]');if(!m)return null;` +
        `var c=m.querySelectorAll('[data-chcnt]');return c.length===3?Array.prototype.map.call(c,function(x){return x.getAttribute('data-chcnt');}).join(','):null;`), 40);
    check('B1 错题模式题量按钮 [3,5,10]', b1 === '3,5,10', b1);
    const b2 = await q(`var m=root.querySelector('[data-role="ch-modal"]');var on=m.querySelector('[data-chcnt].bg-cl-primary-soft');return on?on.getAttribute('data-chcnt'):null;`);
    check('B2 默认选中 5 题', b2 === '5', b2);
    const b3 = await q(`var m=root.querySelector('[data-role="ch-modal"]');return m.innerText.indexOf('不消耗积分')>=0;`);
    check('B3 智能说明含"不消耗积分"文案', b3 === true, b3);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_b_smart.png.jpg');

    // ===== C. 手动勾选 tab =====
    await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-chtab="manual"]').click();return 1;`);
    const c1 = await until('C1 手动清单渲染', () => q(
        `var m=root.querySelector('[data-role="ch-modal"]');if(!m)return null;` +
        `var r=m.querySelectorAll('[data-chrow]');return r.length?{n:r.length,dis:m.querySelectorAll('[data-chrow][disabled]').length,chk:m.querySelectorAll('[data-chrow]:checked').length}:null;`), 40);
    check('C1 去重后 6 行 / 缺答案 1 行禁用 / 默认勾选 5', c1 && c1.n === 6 && c1.dis === 1 && c1.chk === 5, c1);
    const c2 = await q(`var m=root.querySelector('[data-role="ch-modal"]');var r=[].slice.call(m.querySelectorAll('[data-chrow][disabled]'));return r.length===1&&r[0].closest('label').innerText.indexOf('题E')>=0&&r[0].closest('label').innerText.indexOf('缺正确答案')>=0;`);
    check('C2 禁用行为缺答案题E且标注"缺正确答案"', c2 === true, c2);
    const c3 = await q(`var m=root.querySelector('[data-role="ch-modal"]');return m.querySelector('[data-chstart]').textContent;`);
    check('C3 按钮文案"练习所选 5 题"', String(c3).indexOf('练习所选 5 题') >= 0, c3);
    await q(`var m=root.querySelector('[data-role="ch-modal"]');var cb=m.querySelector('[data-chrow]');cb.checked=false;cb.dispatchEvent(new Event('change'));return 1;`);
    const c4 = await q(`var m=root.querySelector('[data-role="ch-modal"]');var s=m.querySelector('[data-chstart]');return {t:s.textContent,d:s.disabled};`);
    check('C4 取消一行后文案变 4 且未禁用', c4 && String(c4.t).indexOf('4') >= 0 && c4.d === false, c4);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_c_manual.png.jpg');

    // ===== D. 智能组卷：3 题 = QA(10)/QB(25)/QC(40)，QE 缺答案跳过 =====
    await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-chtab="smart"]').click();return 1;`);
    await sleep(1);
    await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-chcnt="3"]').click();return 1;`);
    await sleep(1);
    await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-chstart]').click();return 1;`);
    const d1 = await until('D1 答题面板出题', () => q(
        `var p=root.querySelector('[data-role="practice-panel"]');if(!p||p.classList.contains('hidden'))return null;` +
        `if(p.innerText.indexOf('题目生成中')>=0)return null;` +
        `var t=p.innerText;return (t.indexOf('P5CDP')>=0&&t.indexOf('1/3')>=0)?'READY':('BAD:'+t.slice(0,60));`));
    check('D1 智能组卷 3 题第 1 题来自种子错题', d1 === 'READY', d1);
    const d2 = await q(`var p=root.querySelector('[data-role="practice-panel"]');return p.innerText.indexOf('错题练习 · 智能')>=0;`);
    check('D2 面板标题"错题练习 · 智能"', d2 === true, d2);
    const d3 = await q(`var p=root.querySelector('[data-role="practice-panel"]');var m=root.querySelector('[data-role="ch-modal"]');return {opts:p.querySelectorAll('input[name="kp-prac"]').length,modalGone:!m};`);
    check('D3 单选题 4 选项渲染 + 弹窗已关闭', d3 && d3.opts === 4 && d3.modalGone === true, d3);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_d_answer.png.jpg');
    // 不提交作答（提交通道由 pytest 覆盖），关闭面板防污染后续断言
    await q(`var p=root.querySelector('[data-role="practice-panel"]');p.querySelector('[data-role="prac-close"]').click();return 1;`);

    // ===== E. 举一反三弹窗（只验结构，不发 LLM 请求防耗积分） =====
    await q(`var b=root.querySelector('[data-act="analogy"]');b.click();return 1;`);
    const e1 = await until('E1 举一反三弹窗', () => q(
        `var m=root.querySelector('[data-role="ch-modal"]');if(!m)return null;` +
        `var c=m.querySelectorAll('[data-chcnt]');return c.length===3?Array.prototype.map.call(c,function(x){return x.getAttribute('data-chcnt');}).join(','):null;`), 40);
    check('E1 举一反三题量按钮 [5,10,15]', e1 === '5,10,15', e1);
    const e2 = await q(`var m=root.querySelector('[data-role="ch-modal"]');var on=m.querySelector('[data-chcnt].bg-cl-primary-soft');return {sel:on?on.getAttribute('data-chcnt'):null,credit:m.innerText.indexOf('会消耗积分')>=0};`);
    check('E2 默认 10 题 + "会消耗积分"文案', e2 && e2.sel === '10' && e2.credit === true, e2);
    const e3 = await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-chtab="manual"]').click();return 1;`);
    const e4 = await until('E4 手动 tab 按钮文案', () => q(
        `var m=root.querySelector('[data-role="ch-modal"]');if(!m)return null;` +
        `var r=m.querySelectorAll('[data-chrow]');if(!r.length)return null;` +
        `var s=m.querySelector('[data-chstart]');return s.textContent.indexOf('针对所选生成')>=0?s.textContent:null;`), 40);
    check('E4 举一反三手动文案"针对所选生成 5 题"', String(e4).indexOf('针对所选生成 5 题') >= 0, e4);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_e_analogy.png.jpg');
    await q(`var m=root.querySelector('[data-role="ch-modal"]');m.querySelector('[data-role="ch-close"]').click();return 1;`);
    const e5 = await sleep(1).then(() => q(`return !root.querySelector('[data-role="ch-modal"]');`));
    check('E5 关闭按钮下线弹窗', e5 === true, e5);

    // ===== F. 错题编辑：题B 解析修改→保存→回读→还原 =====
    const f0 = await q(LOCATE('qedit', '题B'));
    check('F0 题B 行存在编辑按钮并点击', String(f0).indexOf('CLICK') === 0, f0);
    const f1 = await until('F1 编辑弹层出现', () => q(`var m=root.querySelector('[data-role="qedit-modal"]');return m?'M':null;`));
    check('F1 编辑弹层渲染', f1 === 'M', f1);
    const f2 = await q(
        `var m=root.querySelector('[data-role="qedit-modal"]');if(!m)return null;` +
        `return {c:m.querySelector('[data-role="qe-content"]').value.indexOf('题B')>=0,` +
        `opts:m.querySelectorAll('[data-qe-opt]').length,a:m.querySelector('[data-role="qe-answer"]').value,` +
        `e:m.querySelector('[data-role="qe-expl"]').value};`);
    check('F2 预填(题干题B/4选项/答案A/原解析)', f2 && f2.c && f2.opts === 4 && f2.a === 'A' && String(f2.e).indexOf('P5CDP解析B') >= 0, f2);
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_f_edit.png.jpg');
    // 空题干校验（先存原文，校验后回填）
    await q(`var m=root.querySelector('[data-role="qedit-modal"]');window.__p5origB=m.querySelector('[data-role="qe-content"]').value;m.querySelector('[data-role="qe-content"]').value='';m.querySelector('[data-role="qe-save"]').click();return 1;`);
    const f3 = await q(`var m=root.querySelector('[data-role="qedit-modal"]');return m?(m.querySelector('[data-role="qe-hint"]').innerText.indexOf('题干不能为空')>=0&&m.parentElement!==null?'BLOCKED':'NOT_BLOCKED'):'GONE';`);
    check('F3 空题干被校验拦截', f3 === 'BLOCKED', f3);
    // 改解析保存
    await q(`var m=root.querySelector('[data-role="qedit-modal"]');m.querySelector('[data-role="qe-content"]').value=window.__p5origB;return 1;`);
    const f4pre = await q(`var m=root.querySelector('[data-role="qedit-modal"]');return m.querySelector('[data-role="qe-content"]').value.indexOf('题B')>=0;`);
    check('F4 题干恢复可保存状态', f4pre === true, f4pre);
    await q(`var m=root.querySelector('[data-role="qedit-modal"]');m.querySelector('[data-role="qe-expl"]').value='P5CDP解析B已编辑';m.querySelector('[data-role="qe-save"]').click();return 1;`);
    const f5 = await until('F5 保存后弹层关闭', () => q(`return !root.querySelector('[data-role="qedit-modal"]')?'GONE':null;`));
    check('F5 保存成功弹层关闭', f5 === 'GONE', f5);
    await sleep(2); // 等列表刷新
    // 重新打开回读解析
    await q(LOCATE('qedit', '题B'));
    const f6 = await until('F6 回读编辑弹层', () => q(
        `var m=root.querySelector('[data-role="qedit-modal"]');if(!m)return null;` +
        `var e=m.querySelector('[data-role="qe-expl"]').value;return e.length?e:null;`), 30);
    check('F6 解析已持久化为编辑值', String(f6).indexOf('已编辑') >= 0, f6);
    // 还原并保存
    await q(`var m=root.querySelector('[data-role="qedit-modal"]');m.querySelector('[data-role="qe-expl"]').value='P5CDP解析B';m.querySelector('[data-role="qe-save"]').click();return 1;`);
    const f7 = await until('F7 还原保存弹层关闭', () => q(`return !root.querySelector('[data-role="qedit-modal"]')?'GONE':null;`));
    check('F7 原解析已还原保存', f7 === 'GONE', f7);

    // ===== G. 删除待删题（confirm 覆写为确定，真实删除可丢弃种子行） =====
    await ev("(function(){window.__p5oldConfirm=window.confirm;window.confirm=function(){return true;};return 1;})()");
    const g0 = await q(LOCATE('qdel', '待删题'));
    check('G0 待删题行存在删除按钮并点击', String(g0).indexOf('CLICK') === 0, g0);
    const g1 = await until('G1 删除后列表行6→5且无待删题', () => q(
        `var box=root.querySelector('[data-role="questions-list"]');if(!box)return null;` +
        `return (box.querySelectorAll('[data-qdel]').length===5&&box.innerText.indexOf('P5CDP待删题')<0)?'GONE':null;`), 40);
    check('G1 关联题目列表不再出现待删题', g1 === 'GONE', g1);
    await ev("(function(){window.confirm=window.__p5oldConfirm;return 1;})()");
    await shot(ws, 'e:/LLM/LectureLearnLoop/design/walkthrough/p5_g_after_del.png.jpg');

    // ===== H. 收尾：弹窗互斥与页面稳定 =====
    const h1 = await q(`return {ch:!root.querySelector('[data-role="ch-modal"]'),qe:!root.querySelector('[data-role="qedit-modal"]')};`);
    check('H1 页面无残留浮层', h1 && h1.ch && h1.qe, h1);

    const fails = R.filter(r => !r.ok);
    console.log('RESULT ' + JSON.stringify({ total: R.length, pass: R.length - fails.length, fail: fails.map(f => f.name) }));
    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_p5_assert_out.json', JSON.stringify(R, null, 1));
    ws.close();
    process.exit(fails.length ? 2 : 0);
})().catch(e => { console.error('FATAL', e); process.exit(1); });
