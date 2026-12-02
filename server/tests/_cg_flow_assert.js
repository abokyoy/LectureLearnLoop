// 课文工作台五步流程断言（Task 10，CDP 注入式；mock window.cgGet/cgPost 走纯前端流程）
// 前提：测试 Flask 实例 5010 已启动；headless Chrome --remote-debugging-port=9333
// 用法：node tests/_cg_flow_assert.js   输出 [PASS]/[FAIL]，退出码 0=全过
const fs = require('fs');
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');

const BASE = process.env.LL_SERVER || 'http://127.0.0.1:5010';
const CDP = 'http://127.0.0.1:' + (process.env.LL_CDP_PORT || '9333') + '/json';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const MD = '# 课文标题\n\n## 你需要重点看\n\n概念甲很重要，行内公式 $x^2 + y^2$ 示例。\n\n## 核心概念\n\n### 概念甲\n\n定义与例题。\n\n```python\nprint("demo")\n```\n\n## 重点摘要\n\n$$E = mc^2$$\n';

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

// mock 后端：安装到页面（覆盖 cgGet/cgPost；所有请求记入 __reqLog）
const MOCK = `(function(){
    window.__reqLog = [];
    var LESSON_NEW = { id: 11, module_id: 1, ord: 1, title: '课文甲', description: 'd', est_minutes: 30,
        status: 'new', content_md: null, content_mode: null, pretest_score: null, regen_count: 0, goal_id: 1, subject_name: '断言学科' };
    var LESSON_LEARNED = Object.assign({}, LESSON_NEW, { id: 12, title: '课文乙', status: 'learned',
        content_md: ${JSON.stringify(MD)}, content_mode: 'full', pretest_score: 0.75, regen_count: 1 });
    function qpack(n) { var qs = []; for (var i = 0; i < n; i++) qs.push({ stem: '断言题' + (i + 1) + '：以下哪项正确？', options: ['甲' + i, '乙' + i, '丙' + i, '丁' + i] }); return qs; }
    window.__mockLesson = LESSON_NEW;   // 当前 mock 课文（F5 前切 learned）
    function lessonNow() { return window.__mockLesson.id === 12 ? LESSON_LEARNED : LESSON_NEW; }
    window.cgGet = function (url) {
        window.__reqLog.push('GET ' + url);
        var d;
        if (/\\/pretest$/.test(url)) d = { test_id: 1, kind: 'pretest', questions: qpack(4) };
        else if (/\\/postquiz$/.test(url)) d = { test_id: 2, kind: 'postquiz', questions: qpack(4) };
        else if (/\\/api\\/course\\/lessons\\/(\\d+)$/.test(url)) d = { lesson: lessonNow() };
        else d = {};
        return Promise.resolve(d);
    };
    window.cgPost = function (url, body) {
        window.__reqLog.push('POST ' + url);
        var d;
        if (/\\/pretest$/.test(url)) {
            LESSON_NEW.status = 'content_ready'; LESSON_NEW.content_md = ${JSON.stringify(MD)}; LESSON_NEW.content_mode = 'full'; LESSON_NEW.pretest_score = 0.75;
            d = { score: 0.75, mode: 'full', per_question: [{ stem: 'q1', options: ['a','b','c','d'], user_answer: 0, correct_answer_index: 0, is_correct: true, kp_name: 'k', explanation: '' }], lesson: LESSON_NEW };
        } else if (/\\/postquiz$/.test(url)) {
            LESSON_NEW.status = 'learned';
            d = { score: 1, per_question: [], lesson_status: 'learned' };
        } else d = {};
        return Promise.resolve(d);
    };
    return 'mocked';
})()`;

(async () => {
    const U = 'cgflow_' + Date.now().toString().slice(-6);
    const reg = await httpPost(BASE + '/api/auth/register', { username: U, password: 'Pass1234' });
    if (!reg || !reg.success) throw new Error('register failed: ' + JSON.stringify(reg));

    const { evalJs, shot, close } = await attach(u => /5010|learn_goals|about:blank/.test(u));
    await evalJs("window.stop(); null", false).catch(() => {});
    await evalJs(`location.href=${JSON.stringify(BASE + '/')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.handleMenuClick === 'function'")) break; await sleep(1000); }
    await evalJs(`localStorage.setItem('ll_token', ${JSON.stringify(reg.data.token)}); 'ok'`, false);
    await evalJs(`location.href=${JSON.stringify(BASE + '/learn_goals')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) {
        if (await evalJs("typeof window.openLesson === 'function' && typeof window.renderQuiz === 'function'")) break;
        await sleep(1000);
    }
    const fns = await evalJs("[typeof window.openLesson, typeof window.renderQuiz, !!document.getElementById('cgLessonDrawer')]");
    chk('F0-00 工作台函数与抽屉存在', fns[0] === 'function' && fns[1] === 'function' && fns[2] === true, fns);
    if (fns[0] !== 'function' || fns[1] !== 'function') { console.log('RESULT: FAIL (not implemented)'); close(); process.exit(1); }

    await evalJs(MOCK, false);

    // F1 未学前测：openLesson(11) → 抽屉+前测步+4题
    const f1 = await evalJs(`(async function(){
        openLesson(11);
        await new Promise(r => setTimeout(r, 300));
        var d = document;
        return {
            drawer: !d.getElementById('cgLessonDrawer').classList.contains('hidden'),
            activeStep: (d.querySelector('#cgSteps .cg-step.active') || {}).getAttribute ? d.querySelector('#cgSteps .cg-step.active').getAttribute('data-step') : null,
            steps: d.querySelectorAll('#cgSteps .cg-step').length,
            quizQs: d.querySelectorAll('#cgDrawerBody .cg-quiz-q').length,
            radios: d.querySelectorAll('#cgDrawerBody .cg-quiz-q input[type=radio]').length,
        };
    })()`);
    chk('F1 前测步：抽屉/步骤条/4题16选项', f1.drawer === true && f1.activeStep === 'pretest' && f1.steps === 5 && f1.quizQs === 4 && f1.radios === 16, JSON.stringify(f1));

    // F2 交卷 → 阅读步：MD h2 + TOC
    const f2 = await evalJs(`(async function(){
        var d = document;
        d.querySelectorAll('#cgDrawerBody .cg-quiz-q').forEach(function (q) { q.querySelectorAll('input')[0].checked = true; });
        d.getElementById('cgQuizSubmitBtn').click();
        await new Promise(r => setTimeout(r, 500));
        return {
            activeStep: (d.querySelector('#cgSteps .cg-step.active') || {}).getAttribute ? d.querySelector('#cgSteps .cg-step.active').getAttribute('data-step') : null,
            h2: d.querySelectorAll('#cgMdBody h2').length,
            toc: d.querySelectorAll('#cgToc a').length,
            katex: d.querySelectorAll('#cgMdBody .katex').length,
            postBtn: !!d.getElementById('cgPostquizBtn'),
            reqHasPost: window.__reqLog.some(u => u.indexOf('POST') === 0 && /pretest/.test(u)),
        };
    })()`);
    chk('F2 前测交卷→阅读：MD/TOC/KaTeX/后练入口', f2.activeStep === 'read' && f2.h2 === 3 && f2.toc >= 3 && f2.katex > 0 && f2.postBtn === true && f2.reqHasPost, JSON.stringify(f2));

    // F3 后练：4题 → 交卷 → done 区（结果+标记完成按钮）
    const f3 = await evalJs(`(async function(){
        var d = document;
        d.getElementById('cgPostquizBtn').click();
        await new Promise(r => setTimeout(r, 300));
        var midQs = d.querySelectorAll('#cgDrawerBody .cg-quiz-q').length;
        d.querySelectorAll('#cgDrawerBody .cg-quiz-q').forEach(function (q) { q.querySelectorAll('input')[0].checked = true; });
        d.getElementById('cgQuizSubmitBtn').click();
        await new Promise(r => setTimeout(r, 500));
        return {
            midQs: midQs,
            activeStep: (d.querySelector('#cgSteps .cg-step.active') || {}).getAttribute ? d.querySelector('#cgSteps .cg-step.active').getAttribute('data-step') : null,
            doneBtn: !!d.getElementById('cgDoneBtn'),
            scoreShown: /100%|1\\s*\\/\\s*4|得分/.test(d.getElementById('cgDrawerBody').textContent),
        };
    })()`);
    chk('F3 后练四题→完成步带标记按钮', f3.midQs === 4 && f3.activeStep === 'done' && f3.doneBtn === true, JSON.stringify(f3));

    // F4 标记完成按钮占位可点（T12 接提取确认）
    const f4 = await evalJs(`(function(){ document.getElementById('cgDoneBtn').click(); return window.__cgDone === true; })()`);
    chk('F4 标记完成占位回调', f4 === true, f4);

    // F5 已学课文(12)再进：直接阅读步，不请求 pretest
    const f5 = await evalJs(`(async function(){
        window.__reqLog = [];
        openLesson(12);
        await new Promise(r => setTimeout(r, 400));
        var d = document;
        return {
            activeStep: (d.querySelector('#cgSteps .cg-step.active') || {}).getAttribute ? d.querySelector('#cgSteps .cg-step.active').getAttribute('data-step') : null,
            hasMd: d.querySelectorAll('#cgMdBody h2').length,
            pretestReq: window.__reqLog.filter(u => /pretest/.test(u)).length,
        };
    })()`);
    chk('F5 已学再进直接阅读且不请求前测', f5.activeStep === 'read' && f5.hasMd === 3 && f5.pretestReq === 0, JSON.stringify(f5));

    // F6 renderQuiz 通用组件：8 题包（模块考复用，DRY）
    const f6 = await evalJs(`(function(){
        var host = document.createElement('div'); host.id = 'cgQuizHost6'; document.body.appendChild(host);
        var qs = []; for (var i = 0; i < 8; i++) qs.push({ stem: '模块考题' + i, options: ['a', 'b', 'c', 'd'] });
        renderQuiz(host, { questions: qs }, function () {});
        var n = host.querySelectorAll('.cg-quiz-q').length;
        host.remove();
        return n;
    })()`);
    chk('F6 renderQuiz 8 题复用', f6 === 8, f6);

    // F7 关闭抽屉
    const f7 = await evalJs(`(function(){
        document.getElementById('cgDrawerClose').click();
        return document.getElementById('cgLessonDrawer').classList.contains('hidden');
    })()`);
    chk('F7 关闭抽屉', f7 === true, f7);

    await evalJs(`(async function(){ openLesson(11); await new Promise(r => setTimeout(r, 300)); return 1; })()`);
    await sleep(400);
    const f = await shot('e:/LLM/LectureLearnLoop/design/walkthrough/course_workbench_v1.jpg');
    console.log('shot:', f);

    const ok = FAIL === 0;
    console.log('RESULT: ' + (ok ? 'PASS' : 'FAIL') + ' (' + PASS + '/' + (PASS + FAIL) + ')');
    close();
    process.exit(ok ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
