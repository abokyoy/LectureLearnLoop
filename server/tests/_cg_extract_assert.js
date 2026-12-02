// 提取确认 + 完成流断言（Task 12，CDP 注入式；mock window.cgGet/cgPost）
// 前提：测试 Flask 实例 5010 已启动；headless Chrome --remote-debugging-port=9333
// 用法：node tests/_cg_extract_assert.js   输出 [PASS]/[FAIL]，退出码 0=全过
const fs = require('fs');
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');

const BASE = process.env.LL_SERVER || 'http://127.0.0.1:5010';
const CDP = 'http://127.0.0.1:' + (process.env.LL_CDP_PORT || '9333') + '/json';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const MD = '# 课文标题\n\n## 核心概念\n\n梯度下降通过沿负梯度方向迭代更新参数。\n\n## 重点摘要\n\n$$E = mc^2$$\n';

function getJSON(url) {
    return new Promise((res, rej) => http.get(url, (r) => { let d = ''; r.on('data', c => d += c); r.on('end', () => { try { res(JSON.parse(d)); } catch (e) { rej(e); } }); }).on('error', rej));
}
function httpPost(url, body) {
    return new Promise((res, rej) => {
        const data = JSON.stringify(body);
        const req = http.request(url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } }, (r) => {
            let d = ''; r.on('data', c => d += c); r.on('end', () => { try { res(JSON.parse(d)); } catch (e) { res(null); } });
        });
        req.on('error', rej); req.write(data); req.end();
    });
}
async function attach(matcher) {
    let page = null;
    for (let i = 0; i < 40 && !page; i++) {
        try { page = (await getJSON(CDP)).find(t => t.type === 'page' && matcher(t.url)); } catch (e) {}
        if (!page) await sleep(500);
    }
    if (!page) throw new Error('no target');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    let id = 0;
    const send = (method, params) => new Promise((res, rej) => {
        const mid = ++id;
        const to = setTimeout(() => rej(new Error(method + ' timeout')), 90000);
        const onMsg = (raw) => { const m = JSON.parse(raw.toString()); if (m.id === mid) { ws.off('message', onMsg); clearTimeout(to); m.error ? rej(new Error(JSON.stringify(m.error))) : res(m.result); } };
        ws.on('message', onMsg);
        ws.send(JSON.stringify({ id: mid, method, params: params || {} }));
    });
    await send('Page.enable');
    const evalJs = async (expression, awaitPromise = true) => {
        const r = await send('Runtime.evaluate', { expression, awaitPromise, returnByValue: true });
        if (r.exceptionDetails) throw new Error('page exception: ' + ((r.exceptionDetails.exception && r.exceptionDetails.exception.description) || r.exceptionDetails.text));
        return r.result.value;
    };
    const shot = (file) => new Promise((resolve, reject) => {
        const mid = ++id;
        const to = setTimeout(() => reject(new Error('screenshot timeout')), 90000);
        const onMsg = (raw) => { const m = JSON.parse(raw.toString()); if (m.id === mid) { ws.off('message', onMsg); clearTimeout(to); m.result && m.result.data ? (fs.writeFileSync(file, Buffer.from(m.result.data, 'base64')), resolve(file)) : reject(new Error('no data')); } };
        ws.on('message', onMsg);
        ws.send(JSON.stringify({ id: mid, method: 'Page.captureScreenshot', params: { format: 'jpeg', quality: 70 } }));
    });
    return { evalJs, shot, close: () => ws.close() };
}
let PASS = 0, FAIL = 0;
function chk(name, cond, detail) {
    if (cond) { PASS++; console.log('[PASS] ' + name); }
    else { FAIL++; console.log('[FAIL] ' + name + ' :: ' + String(detail).slice(0, 400)); }
}

// mock：课文流程到后练结果屏 + extract/confirm/complete/tree
const MOCK = `(function(){
    window.__reqLog = []; window.__postBodies = []; window.__extractFail = false;
    var GOAL = { id: 1, subject_name: '断言学科', goal_text: '断言目标', status: 'ready', created_time: '2026-11-11 09:00:00' };
    var MODS = [ { id: 1, ord: 1, title: '模块一', description: 'd', lessons: [ { id: 11, ord: 1, title: '课文甲', status: 'new' } ] } ];
    var L = { id: 11, module_id: 1, ord: 1, title: '课文甲', description: 'd', est_minutes: 30, status: 'new', content_md: null, content_mode: null, pretest_score: null, regen_count: 0, goal_id: 1, subject_name: '断言学科' };
    function qpack(n) { var qs = []; for (var i = 0; i < n; i++) qs.push({ stem: '断言题' + (i + 1), options: ['甲' + i, '乙' + i, '丙' + i, '丁' + i] }); return qs; }
    window.cgGet = function (url) {
        window.__reqLog.push('GET ' + url);
        var d = {};
        if (/\\/api\\/course\\/goals$/.test(url)) d = { goals: [GOAL] };
        else if (/\\/tree$/.test(url)) d = { goal: GOAL, modules: MODS, progress: { done: 0, total: 1 } };
        else if (/\\/pretest$/.test(url)) d = { test_id: 1, kind: 'pretest', questions: qpack(4) };
        else if (/\\/postquiz$/.test(url)) d = { test_id: 2, kind: 'postquiz', questions: qpack(4) };
        else if (/\\/api\\/course\\/lessons\\/11$/.test(url)) d = { lesson: L };
        return Promise.resolve(d);
    };
    window.cgPost = function (url, body) {
        window.__reqLog.push('POST ' + url); window.__postBodies.push({ u: url, b: body });
        var d = {};
        if (/\\/extract$/.test(url)) {
            if (window.__extractFail) { var er = new Error('未能从课文提取到有效知识点'); er.status = 400; return Promise.reject(er); }
            d = { points: [
                { name: '知识点甲', description: '描述甲', category: '概念', importance: '高', match_status: '无相似知识点（新知识点）', similar_count: 0 },
                { name: '知识点乙', description: '描述乙', category: '方法', importance: '中等', match_status: '已存在相似知识点', similar_count: 2 } ] };
        } else if (/\\/api\\/knowledge\\/confirm/.test(url)) {
            d = { saved_point_ids: [101, 102] };
        } else if (/\\/complete$/.test(url)) {
            L.status = 'done';
            d = { status: 'done', done_time: '2026-11-11 12:00:00' };
        } else if (/\\/pretest$/.test(url)) {
            L.status = 'content_ready'; L.content_md = ${JSON.stringify(MD)}; L.content_mode = 'full'; L.pretest_score = 0.75;
            d = { score: 0.75, mode: 'full', per_question: [], lesson: L };
        } else if (/\\/postquiz$/.test(url)) {
            L.status = 'learned';
            d = { score: 1, per_question: [{ stem: '题1', is_correct: true }], lesson_status: 'learned' };
        }
        return Promise.resolve(d);
    };
    return 'mocked';
})()`;

(async () => {
    const U = 'cgkpx_' + Date.now().toString().slice(-6);
    const reg = await httpPost(BASE + '/api/auth/register', { username: U, password: 'Pass1234' });
    if (!reg || !reg.success) throw new Error('register failed: ' + JSON.stringify(reg));

    const { evalJs, shot, close } = await attach(u => /5010|learn_goals|about:blank/.test(u));
    await evalJs("window.stop(); null", false).catch(() => {});
    await evalJs(`location.href=${JSON.stringify(BASE + '/')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.handleMenuClick === 'function'")) break; await sleep(1000); }
    await evalJs(`localStorage.setItem('ll_token', ${JSON.stringify(reg.data.token)}); 'ok'`, false);
    await evalJs(`location.href=${JSON.stringify(BASE + '/learn_goals')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) {
        if (await evalJs("typeof window.cgExtractConfirm === 'function'")) break;
        await sleep(1000);
    }
    const t0 = await evalJs("typeof window.cgExtractConfirm");
    chk('X0-00 cgExtractConfirm 已暴露', t0 === 'function', t0);
    if (t0 !== 'function') { console.log('RESULT: FAIL (not implemented)'); close(); process.exit(1); }

    await evalJs(MOCK, false);

    // 走到后练结果屏：前测交卷 → 阅读 → 后练交卷
    const warm = await evalJs(`(async function(){
        var d = document;
        openLesson(11);
        await new Promise(r => setTimeout(r, 300));
        d.querySelectorAll('#cgDrawerBody .cg-quiz-q').forEach(function (q) { q.querySelectorAll('input')[0].checked = true; });
        d.getElementById('cgQuizSubmitBtn').click();
        await new Promise(r => setTimeout(r, 500));
        d.getElementById('cgPostquizBtn').click();
        await new Promise(r => setTimeout(r, 300));
        d.querySelectorAll('#cgDrawerBody .cg-quiz-q').forEach(function (q) { q.querySelectorAll('input')[0].checked = true; });
        d.getElementById('cgQuizSubmitBtn').click();
        await new Promise(r => setTimeout(r, 500));
        return !!d.getElementById('cgDoneBtn');
    })()`);
    chk('X0-01 已走到后练结果屏', warm === true, warm);

    // X1 点标记完成 → extract 请求 → 确认列表 2 项默认全勾
    const x1 = await evalJs(`(async function(){
        var d = document;
        d.getElementById('cgDoneBtn').click();
        await new Promise(r => setTimeout(r, 500));
        return {
            extractReq: window.__reqLog.filter(function (x) { return x.indexOf('POST') === 0 && /extract/.test(x); }).length,
            items: d.querySelectorAll('.cg-kp-item').length,
            checked: d.querySelectorAll('.cg-kp-item input.cg-kp-chk:checked').length,
            txt: d.getElementById('cgDrawerBody').textContent,
        };
    })()`);
    chk('X1-01 extract 已请求且列表渲染', x1.extractReq >= 1 && x1.items === 2 && x1.checked === 2, JSON.stringify(x1).slice(0, 300));
    chk('X1-02 相似提示展示', /知识点甲/.test(x1.txt) && /已存在相似知识点/.test(x1.txt) && /2 个相似/.test(x1.txt), x1.txt.slice(0, 200));

    // X2 取消第二项 → 确认入库：confirmations 1 条 action=new → complete → 完成屏 → 返回刷新树
    const x2 = await evalJs(`(async function(){
        var d = document;
        var chk2 = d.querySelector('.cg-kp-chk[data-kidx="1"]');
        chk2.checked = false;
        d.getElementById('cgKpOkBtn').click();
        await new Promise(r => setTimeout(r, 800));
        var conf = window.__postBodies.filter(function (x) { return /knowledge\\/confirm/.test(x.u); })[0] || {};
        var bodyTxt = d.getElementById('cgDrawerBody').textContent;
        var doneShown = /已完成/.test(bodyTxt);
        var backBtn = d.getElementById('cgCloseAfterDone');
        if (backBtn) backBtn.click();
        await new Promise(r => setTimeout(r, 600));
        return {
            confN: (conf.b && conf.b.confirmations) ? conf.b.confirmations.length : -1,
            c0: ((conf.b && conf.b.confirmations) || [])[0] || {},
            completeReq: window.__reqLog.filter(function (x) { return x.indexOf('POST') === 0 && /\\/complete/.test(x); }).length,
            doneShown: doneShown,
            drawerClosed: d.getElementById('cgLessonDrawer').classList.contains('hidden'),
            treeAfter: window.__reqLog.filter(function (x) { return /tree/.test(x); }).length,
        };
    })()`);
    chk('X2-01 仅勾选项入库且口径正确', x2.confN === 1 && x2.c0.action === 'new' && x2.c0.subject_name === '断言学科' && x2.c0.point_data && x2.c0.point_data.point_name === '知识点甲', JSON.stringify(x2).slice(0, 400));
    chk('X2-02 complete 请求与完成屏', x2.completeReq >= 1 && x2.doneShown === true, JSON.stringify(x2).slice(0, 200));
    chk('X2-03 返回后抽屉关闭并刷新树', x2.drawerClosed === true && x2.treeAfter >= 1, JSON.stringify(x2));

    // X3 提取为空（400）：提示 + 仅标记完成按钮 → complete 仍可用
    const x3 = await evalJs(`(async function(){
        var d = document;
        window.__extractFail = true;
        window.__reqLog = []; window.__postBodies = [];
        var L2 = null; // 重置课文状态：重开 mock 对象已被置 done，直接改回
        openLesson(11);
        await new Promise(r => setTimeout(r, 400));
        // 课文已 done 会进阅读步：直接调 cgExtractConfirm 走失败分支
        cgExtractConfirm(11);
        await new Promise(r => setTimeout(r, 400));
        var bodyTxt = d.getElementById('cgDrawerBody').textContent;
        var skip = d.getElementById('cgSkipKpBtn');
        var hasSkip = !!skip;
        if (skip) skip.click();
        await new Promise(r => setTimeout(r, 600));
        return {
            hasSkip: hasSkip, txt: bodyTxt.slice(0, 120),
            completeReq: window.__reqLog.filter(function (x) { return x.indexOf('POST') === 0 && /\\/complete/.test(x); }).length,
            doneShown: /已完成/.test(d.getElementById('cgDrawerBody').textContent),
        };
    })()`);
    chk('X3-01 提取失败降级为仅标记完成', x3.hasSkip === true && /未能从课文提取/.test(x3.txt), JSON.stringify(x3).slice(0, 300));
    chk('X3-02 跳过后仍能 complete', x3.completeReq >= 1 && x3.doneShown === true, JSON.stringify(x3).slice(0, 200));

    // 截图：确认列表界面
    await evalJs(`(async function(){
        var d = document;
        window.__extractFail = false;
        cgExtractConfirm(11);
        await new Promise(r => setTimeout(r, 400));
        return 1;
    })()`);
    await sleep(300);
    const f = await shot('e:/LLM/LectureLearnLoop/design/walkthrough/course_extract_v1.jpg');
    console.log('shot:', f);

    const ok = FAIL === 0;
    console.log('RESULT: ' + (ok ? 'PASS' : 'FAIL') + ' (' + PASS + '/' + (PASS + FAIL) + ')');
    close();
    process.exit(ok ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
