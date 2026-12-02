// 外围 UI 断言（Task 11：成绩历史展开 / 模块考 / 课内问答 / 扩展 / 重生成；CDP 注入式，mock 后端）
// 前提：测试 Flask 实例 5010 已启动；headless Chrome --remote-debugging-port=9333
// 用法：node tests/_cg_ext_assert.js   输出 [PASS]/[FAIL]，退出码 0=全过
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

// mock 后端：goals/tree/attempts/exam/chat/extend/regenerate 全通道；请求记 __reqLog（含 body）
const MOCK = `(function(){
    window.__reqLog = []; window.__postBodies = [];
    var GOAL = { id: 1, subject_name: '断言学科', goal_text: '断言目标', status: 'ready', created_time: '2026-11-11 09:00:00' };
    window.__mods = [
        { id: 1, ord: 1, title: '模块一', description: 'd', lessons: [
            { id: 11, ord: 1, title: '课文甲', status: 'new' }, { id: 12, ord: 2, title: '课文乙', status: 'learned' }, { id: 13, ord: 3, title: '课文丙', status: 'done' } ] },
        { id: 2, ord: 2, title: '模块二', description: 'd', lessons: [
            { id: 21, ord: 1, title: '课文丁', status: 'new' }, { id: 22, ord: 2, title: '课文戊', status: 'pretested' } ] } ];
    var L11 = { id: 11, module_id: 1, ord: 1, title: '课文甲', description: 'd', est_minutes: 30, status: 'new', content_md: null, content_mode: null, pretest_score: null, regen_count: 0, goal_id: 1, subject_name: '断言学科' };
    var L12 = { id: 12, module_id: 1, ord: 2, title: '课文乙', description: 'd', est_minutes: 30, status: 'learned', content_md: ${JSON.stringify(MD)}, content_mode: 'full', pretest_score: 0.75, regen_count: 1, goal_id: 1, subject_name: '断言学科' };
    var ATTEMPTS = [
        { id: 1, test_id: 1, kind: 'pretest', lesson_title: '课文甲', score: 0.5, created_time: '2026-11-11 10:00:00',
          detail: { per_question: [ { stem: '错题一', is_correct: false }, { stem: '错题二', is_correct: false }, { stem: '对题一', is_correct: true }, { stem: '对题二', is_correct: true } ] } },
        { id: 2, test_id: 2, kind: 'postquiz', lesson_title: '课文乙', score: 1, created_time: '2026-11-11 11:00:00', detail: null } ];
    function qpack(n) { var qs = []; for (var i = 0; i < n; i++) qs.push({ stem: '断言题' + (i + 1), options: ['甲' + i, '乙' + i, '丙' + i, '丁' + i] }); return qs; }
    window.cgGet = function (url) {
        window.__reqLog.push({ u: 'GET ' + url });
        var d = {};
        if (/\\/api\\/course\\/goals$/.test(url)) d = { goals: [GOAL] };
        else if (/\\/tree$/.test(url)) d = { goal: GOAL, modules: window.__mods, progress: { done: 1, total: 5 } };
        else if (/\\/attempts$/.test(url)) d = { attempts: ATTEMPTS };
        else if (/\\/exam$/.test(url)) d = { test_id: 9, kind: 'moduleexam', questions: qpack(8) };
        else if (/\\/api\\/course\\/lessons\\/(\\d+)$/.test(url)) d = { lesson: RegExp.$1 === '12' ? (window.__forceRegenMax ? (L12.regen_count = 3, L12) : L12) : L11 };
        return Promise.resolve(d);
    };
    window.cgPost = function (url, body) {
        window.__reqLog.push({ u: 'POST ' + url }); window.__postBodies.push({ u: url, b: body });
        var d = {};
        if (/\\/exam$/.test(url)) {
            d = { score: 0.75, per_question: [ { stem: '考错题一', is_correct: false }, { stem: '考对题一', is_correct: true } ] };
        } else if (/\\/chat$/.test(url)) {
            d = { answer: '这是断言回答' + window.__postBodies.filter(function (x) { return /chat/.test(x.u); }).length };
        } else if (/\\/extend$/.test(url)) {
            if ((body || {}).action === 'add_module') {
                window.__mods.push({ id: 99, ord: 3, title: '扩展模块', description: 'd', lessons: [
                    { id: 91, ord: 1, title: '扩课一', status: 'new' }, { id: 92, ord: 2, title: '扩课二', status: 'new' }, { id: 93, ord: 3, title: '扩课三', status: 'new' } ] });
            }
            d = { goal: GOAL, modules: window.__mods, progress: { done: 1, total: 8 } };
        } else if (/\\/regenerate$/.test(url)) {
            L12.regen_count += 1; L12.content_md = ${JSON.stringify(MD)};
            d = { lesson: L12 };
        }
        return Promise.resolve(d);
    };
    return 'mocked';
})()`;

(async () => {
    const U = 'cgext_' + Date.now().toString().slice(-6);
    const reg = await httpPost(BASE + '/api/auth/register', { username: U, password: 'Pass1234' });
    if (!reg || !reg.success) throw new Error('register failed: ' + JSON.stringify(reg));

    const { evalJs, shot, close } = await attach(u => /5010|learn_goals|about:blank/.test(u));
    await evalJs("window.stop(); null", false).catch(() => {});
    await evalJs(`location.href=${JSON.stringify(BASE + '/')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.handleMenuClick === 'function'")) break; await sleep(1000); }
    await evalJs(`localStorage.setItem('ll_token', ${JSON.stringify(reg.data.token)}); 'ok'`, false);
    await evalJs(`location.href=${JSON.stringify(BASE + '/learn_goals')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) {
        if (await evalJs("typeof window.openLesson === 'function' && typeof window.openModuleExam === 'function' && typeof window.cgOpenExt === 'function'")) break;
        await sleep(1000);
    }
    const fns = await evalJs("[typeof window.openLesson, typeof window.openModuleExam, typeof window.cgOpenExt, typeof window.cgSelectGoal, !!document.getElementById('cgExtModal')]");
    chk('E0-00 外围 UI 函数与扩展弹窗存在', fns[1] === 'function' && fns[2] === 'function' && fns[3] === 'function' && fns[4] === true, fns);
    if (fns[1] !== 'function' || fns[2] !== 'function') { console.log('RESULT: FAIL (not implemented)'); close(); process.exit(1); }

    await evalJs(MOCK, false);
    await evalJs(`(async function(){ cgSelectGoal(1); await new Promise(r => setTimeout(r, 400)); return 1; })()`);

    // E1 成绩历史：两行 + 展开明细（只列错题）+ 无明细降级
    const e1 = await evalJs(`(async function(){
        var d = document;
        switchCgView('history');
        await new Promise(r => setTimeout(r, 300));
        var rows = d.querySelectorAll('#cgHistoryBox .cg-hist-row');
        var n = rows.length;
        if (rows[0]) rows[0].click();
        await new Promise(r => setTimeout(r, 100));
        var det0 = (d.querySelector('#cgHistoryBox .cg-hist-detail') || {}).textContent || '';
        if (rows[1]) rows[1].click();
        await new Promise(r => setTimeout(r, 100));
        var dets = [].map.call(d.querySelectorAll('#cgHistoryBox .cg-hist-detail'), function (x) { return x.textContent; }).join('|');
        return { n: n, det0: det0, dets: dets };
    })()`);
    chk('E1-01 历史两行', e1.n === 2, JSON.stringify(e1));
    chk('E1-02 展开只列错题', /错题一/.test(e1.det0) && /错题二/.test(e1.det0) && !/对题/.test(e1.det0), e1.det0);
    chk('E1-03 无明细行降级提示', /无明细|暂无明细/.test(e1.dets), e1.dets);

    // E2 模块考：openModuleExam → 8 题 → 交卷 → 得分+逐题 → 关闭
    const e2 = await evalJs(`(async function(){
        var d = document;
        openModuleExam(1);
        await new Promise(r => setTimeout(r, 400));
        var drawerOpen = !d.getElementById('cgLessonDrawer').classList.contains('hidden');
        var quizQs = d.querySelectorAll('#cgDrawerBody .cg-quiz-q').length;
        var before = window.__reqLog.filter(function (x) { return /modules\\/1\\/exam/.test(x.u); }).length;
        d.querySelectorAll('#cgDrawerBody .cg-quiz-q').forEach(function (q) { q.querySelectorAll('input')[0].checked = true; });
        d.getElementById('cgQuizSubmitBtn').click();
        await new Promise(r => setTimeout(r, 500));
        var bodyTxt = d.getElementById('cgDrawerBody').textContent;
        var postCnt = window.__reqLog.filter(function (x) { return x.u.indexOf('POST') === 0 && /modules\\/1\\/exam/.test(x.u); }).length;
        var res = { drawerOpen: drawerOpen, quizQs: quizQs, before: before, bodyTxt: bodyTxt, postCnt: postCnt };
        d.getElementById('cgDrawerClose').click();
        return res;
    })()`);
    chk('E2-01 模块考抽屉+8题', e2.drawerOpen === true && e2.quizQs === 8 && e2.before >= 1, JSON.stringify(e2).slice(0, 300));
    chk('E2-02 交卷后得分与逐题', /75/.test(e2.bodyTxt) && /考错题一/.test(e2.bodyTxt) && /✗/.test(e2.bodyTxt) && e2.postCnt >= 1, e2.bodyTxt.slice(0, 200));

    // E3 课内问答：阅读视图侧栏 → 发送 → Q/A 上屏 → 二次提问 history 回传
    const e3 = await evalJs(`(async function(){
        var d = document;
        openLesson(12);
        await new Promise(r => setTimeout(r, 500));
        var panel = !!d.getElementById('cgChatPanel');
        var inp = d.getElementById('cgChatInput'), send = d.getElementById('cgChatSend');
        if (!inp || !send) return { panel: panel, missing: true };
        inp.value = '什么是梯度下降？'; send.click();
        await new Promise(r => setTimeout(r, 400));
        var msgs1 = d.querySelectorAll('#cgChatList .cg-chat-msg').length;
        inp = d.getElementById('cgChatInput'); send = d.getElementById('cgChatSend');
        inp.value = '学习率怎么选？'; send.click();
        await new Promise(r => setTimeout(r, 400));
        var bodies = window.__postBodies.filter(function (x) { return /chat/.test(x.u); });
        var listTxt = (d.getElementById('cgChatList') || {}).textContent || '';
        return { panel: panel, msgs1: msgs1, msgs2: d.querySelectorAll('#cgChatList .cg-chat-msg').length,
                 h0: (bodies[0] || {}).b ? ((bodies[0].b.history || []).length) : -1,
                 h1: (bodies[1] || {}).b ? ((bodies[1].b.history || []).length) : -1,
                 q1: (bodies[1] || {}).b ? bodies[1].b.question : '', listTxt: listTxt };
    })()`);
    chk('E3-01 问答面板存在且首问上屏', e3.panel === true && e3.missing !== true && e3.msgs1 === 2, JSON.stringify(e3).slice(0, 300));
    chk('E3-02 二次提问回传历史', e3.h0 === 0 && e3.h1 === 1 && /断言回答1/.test(e3.listTxt), JSON.stringify(e3).slice(0, 400));

    // E4 扩展课程：cgOpenExt → add_module 确认 → POST extend → 树刷新 5→8 课文
    const e4 = await evalJs(`(async function(){
        var d = document;
        d.getElementById('cgDrawerClose').click();
        switchCgView('map');
        await new Promise(r => setTimeout(r, 200));
        var n0 = d.querySelectorAll('#cgMapHolder .cg-lesson').length;
        cgOpenExt();
        var modalOn = !d.getElementById('cgExtModal').classList.contains('hidden');
        d.querySelector('input[name=cgExtAction][value=add_module]').checked = true;
        d.getElementById('cgExtOk').click();
        await new Promise(r => setTimeout(r, 800));
        var n1 = d.querySelectorAll('#cgMapHolder .cg-lesson').length;
        var post = window.__postBodies.filter(function (x) { return /extend/.test(x.u); })[0] || {};
        return { n0: n0, modalOn: modalOn, n1: n1, action: post.b && post.b.action,
                 modalClosed: d.getElementById('cgExtModal').classList.contains('hidden') };
    })()`);
    chk('E4-01 扩展弹窗打开与关闭', e4.modalOn === true && e4.modalClosed === true, JSON.stringify(e4).slice(0, 200));
    chk('E4-02 extend 请求+树追加刷新', e4.action === 'add_module' && e4.n0 === 5 && e4.n1 === 8, JSON.stringify(e4));

    // E5 重生成：阅读步按钮（1/3）→ 点击 POST → 2/3 → 上限禁用
    const e5 = await evalJs(`(async function(){
        var d = document;
        openLesson(12);
        await new Promise(r => setTimeout(r, 500));
        var btn = d.getElementById('cgRegenBtn');
        if (!btn) return { missing: true };
        var t0 = btn.textContent;
        btn.click();
        await new Promise(r => setTimeout(r, 500));
        var t1 = (d.getElementById('cgRegenBtn') || {}).textContent || '';
        var postCnt = window.__reqLog.filter(function (x) { return x.u.indexOf('POST') === 0 && /regenerate/.test(x.u); }).length;
        return { t0: t0, t1: t1, postCnt: postCnt };
    })()`);
    chk('E5-01 重生成按钮计数显示', /1\/3/.test(e5.t0 || '') && /2\/3/.test(e5.t1 || '') && e5.postCnt >= 1, JSON.stringify(e5));
    const e5b = await evalJs(`(async function(){
        var d = document;
        cgSelectGoal(1);
        await new Promise(r => setTimeout(r, 300));
        // 直接把 mock 课文推到上限再进
        window.__forceRegenMax = true;
        openLesson(12);
        await new Promise(r => setTimeout(r, 400));
        var btn = d.getElementById('cgRegenBtn');
        return { exists: !!btn, disabled: btn ? (btn.disabled || /已达上限/.test(btn.textContent)) : true };
    })()`);
    chk('E5-02 重生成上限禁用', e5b.exists && e5b.disabled === true, JSON.stringify(e5b));

    await evalJs(`(async function(){ document.getElementById('cgDrawerClose').click(); switchCgView('history'); await new Promise(r => setTimeout(r, 300)); var d = document; var rows = d.querySelectorAll('#cgHistoryBox .cg-hist-row'); if (rows[0]) rows[0].click(); return 1; })()`);
    await sleep(300);
    const f = await shot('e:/LLM/LectureLearnLoop/design/walkthrough/course_ext_v1.jpg');
    console.log('shot:', f);

    const ok = FAIL === 0;
    console.log('RESULT: ' + (ok ? 'PASS' : 'FAIL') + ' (' + PASS + '/' + (PASS + FAIL) + ')');
    close();
    process.exit(ok ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
