// 课程地图 A-Learn 栏目流 + 大纲视图断言（Task 9 改版：去 dagre，模块成列左→右、列内课文上→下、铺满整页）
// 前提：Flask 实例已启动（LL_SERVER 可指向 5010 测试实例或 9992 正式实例）；headless Chrome --remote-debugging-port=9333
// 用法：node tests/_cg_tree_assert.js   输出 [PASS]/[FAIL]，退出码 0=全过
const fs = require('fs');
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules'); // ws 依赖装在 desktop
const WebSocket = require('ws');

const BASE = process.env.LL_SERVER || 'http://127.0.0.1:5010';
const CDP = 'http://127.0.0.1:' + (process.env.LL_CDP_PORT || '9333') + '/json';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 固定树：2 模块 5 课文，覆盖全部 5 种状态
const TREE = {
    goal: { id: 9001, goal_text: '断言目标：掌握断言学基础', subject_name: '断言学科', status: 'generating' },
    modules: [
        { id: 1, title: '模块甲·基础', ordinal: 1, lessons: [
            { id: 11, ord: 1, title: '课文A-new', description: 'd', est_minutes: 10, status: 'new', content_mode: null, pretest_score: null, regen_count: 0 },
            { id: 12, ord: 2, title: '课文B-pretested', description: 'd', est_minutes: 10, status: 'pretested', content_mode: null, pretest_score: 0.5, regen_count: 0 },
            { id: 13, ord: 3, title: '课文C-learned', description: 'd', est_minutes: 10, status: 'learned', content_mode: 'full', pretest_score: 0.25, regen_count: 1 } ] },
        { id: 2, title: '模块乙·进阶', ordinal: 2, lessons: [
            { id: 21, ord: 1, title: '课文D-content_ready', description: 'd', est_minutes: 10, status: 'content_ready', content_mode: 'concise', pretest_score: 1, regen_count: 0 },
            { id: 22, ord: 2, title: '课文E-done', description: 'd', est_minutes: 10, status: 'done', content_mode: 'full', pretest_score: 0.75, regen_count: 0 } ] },
    ],
    progress: { done: 1, total: 5 },
};
const EXPECT_NODES = 1 + 2 + 5;   // 目标 + 模块 + 课文（头部条 + 列数 + 卡片数）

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
    if (!page) throw new Error('no target for ' + matcher);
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
    else { FAIL++; console.log('[FAIL] ' + name + ' :: ' + String(detail).slice(0, 300)); }
}

(async () => {
    // 0) 注册一次性断言用户，拿 token（仅登录态用，不产生业务数据）
    const U = 'cgmap_' + Date.now().toString().slice(-6);
    const reg = await httpPost(BASE + '/api/auth/register', { username: U, password: 'Pass1234' });
    if (!reg || !reg.success) throw new Error('register failed: ' + JSON.stringify(reg));
    const TOKEN = reg.data.token;

    const { evalJs, shot, close } = await attach(u => /5010|9992|learn_goals|about:blank/.test(u));
    await evalJs("window.stop(); null", false).catch(() => {});
    await evalJs(`location.href=${JSON.stringify(BASE + '/')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.handleMenuClick === 'function'")) break; await sleep(1000); }
    await evalJs(`localStorage.setItem('ll_token', ${JSON.stringify(TOKEN)}); 'ok'`, false);
    await evalJs(`location.href=${JSON.stringify(BASE + '/learn_goals')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) {
        if (await evalJs("typeof window.renderCourseTree === 'function' && typeof window.switchCgView === 'function'")) break;
        await sleep(1000);
    }
    const fns = await evalJs("[typeof window.renderCourseTree, typeof window.renderCourseOutline, typeof window.switchCgView]");
    chk('T9-00 渲染函数已暴露', fns[0] === 'function' && fns[1] === 'function' && fns[2] === 'function', fns);
    if (fns[0] !== 'function') { console.log('RESULT: FAIL (not implemented)'); close(); process.exit(1); }

    // 1) 注入固定树渲染地图（A-Learn 栏目流，纯 HTML 无 dagre）
    const inj = await evalJs(`(function(){
        window.__cgOpen = null;
        window.openLesson = function (lid) { window.__cgOpen = lid; };
        switchCgView('map');
        renderCourseTree(${JSON.stringify(TREE)});
        var d = document;
        var cols = Array.from(d.querySelectorAll('#cgMapCols .cg-map-col'));
        var R = function (n) { return n.getBoundingClientRect(); };
        var lessonRects = {};
        Array.from(d.querySelectorAll('#cgTreeBox .cg-lesson')).forEach(function (n) {
            lessonRects[n.getAttribute('data-lid')] = { left: Math.round(R(n).left), top: Math.round(R(n).top) };
        });
        var holder = d.getElementById('cgMapHolder');
        return {
            cols: cols.length,
            lessons: d.querySelectorAll('#cgTreeBox .cg-lesson').length,
            examBtns: Array.from(d.querySelectorAll('#cgTreeBox .cg-map-exam')).map(b => b.getAttribute('data-mid')),
            statuses: Array.from(d.querySelectorAll('#cgTreeBox .cg-lesson')).map(n => n.getAttribute('data-status')),
            legend: !!d.getElementById('cgLegend'),
            legendItems: d.querySelectorAll('#cgLegend .cg-leg-item').length,
            goalShown: (d.getElementById('cgMapHolder').textContent || '').indexOf('断言目标') >= 0,
            colLefts: cols.map(n => Math.round(R(n).left)),
            colRights: cols.map(n => Math.round(R(n).right)),
            holderLeft: Math.round(R(holder).left),
            holderRight: Math.round(R(holder).right),
            lessonRects: lessonRects,
            noSvg: d.querySelectorAll('#cgTreeBox svg').length === 0,
        };
    })()`);
    chk('T9-01 栏目流渲染(2列/5卡/无SVG)', inj.cols === 2 && inj.lessons === 5 && inj.noSvg === true, JSON.stringify(inj));
    chk('T9-02 节点状态色属性', JSON.stringify((inj.statuses || []).slice().sort()) === JSON.stringify(['content_ready', 'done', 'learned', 'new', 'pretested']), inj.statuses);
    chk('T9-03 图例 4 项', inj.legend === true && inj.legendItems === 4, JSON.stringify(inj));
    chk('T9-10 目标头部条可见', inj.goalShown === true, inj.goalShown);
    chk('T9-11 每模块带模块考按钮', JSON.stringify((inj.examBtns || []).slice().sort()) === JSON.stringify(['1', '2']), inj.examBtns);

    // 1b) 业务顺序：模块列左→右按序，同列课文上→下按序，列1整体在列2左侧；栏目铺满容器宽度
    const lr = inj.lessonRects || {};
    chk('T9-08 模块列从左到右按序', (inj.colLefts || [])[0] < (inj.colLefts || [])[1], inj.colLefts);
    chk('T9-09 课文顺序(11<12<13 上到下, 21<22 上到下, 列1在左)',
        lr[11] && lr[12] && lr[13] && lr[21] && lr[22] &&
        lr[11].top < lr[12].top && lr[12].top < lr[13].top &&
        lr[21].top < lr[22].top && lr[13].left < lr[21].left, JSON.stringify(lr));
    // 评审Major-1：旧断言「末列右沿≈容器右沿」与 max-w-[380px] 矛盾（少模块宽容器必挂）；
    // 改为断言 flex-1 真实契约：每列被撑开到≥ min-w，且首列贴容器左沿（铺满从左侧起算）
    const colW = (inj.colLefts || []).map((l, i) => (inj.colRights || [])[i] - l);
    chk('T9-12 栏目 flex-1 撑开(每列宽≥230，首列贴容器左沿)',
        colW.length > 0 && colW.every(w => w >= 228) && (inj.colLefts[0] - inj.holderLeft) <= 8,
        JSON.stringify({ w: colW, hl: inj.holderLeft, c0: (inj.colLefts || [])[0] }));

    // 2) 点课文节点 → openLesson 回调
    const clicked = await evalJs(`(function(){
        var n = Array.from(document.querySelectorAll('#cgTreeBox .cg-lesson')).find(x => x.getAttribute('data-lid') === '13');
        if (!n) return {__err: 'lesson 13 not found'};
        n.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        return {got: window.__cgOpen};
    })()`);
    chk('T9-04 点课文触发 openLesson(13)', clicked.got === 13 || clicked.got === '13', JSON.stringify(clicked));

    // 3) 大纲视图：模块头完成数 + 课文行
    const ol = await evalJs(`(function(){
        switchCgView('outline');
        var d = document;
        var ob = d.getElementById('cgOutlineBox');
        return {
            visible: ob && !ob.classList.contains('hidden'),
            mapHidden: d.getElementById('cgTreeBox').classList.contains('hidden'),
            mods: d.querySelectorAll('#cgOutlineBox .cg-ol-mod').length,
            lessons: d.querySelectorAll('#cgOutlineBox .cg-ol-lesson').length,
            headTexts: Array.from(d.querySelectorAll('#cgOutlineBox .cg-ol-mod')).map(x => x.textContent),
        };
    })()`);
    chk('T9-05 大纲切换与行数', ol.visible === true && ol.mapHidden === true && ol.mods === 2 && ol.lessons === 5, JSON.stringify(ol));
    chk('T9-06 模块头完成计数(0/3, 1/2)', /0\s*\/\s*3/.test((ol.headTexts || [])[0] || '') && /1\s*\/\s*2/.test((ol.headTexts || [])[1] || ''), ol.headTexts);

    // 4) 切回地图复位
    const back = await evalJs(`(function(){ switchCgView('map');
        return { mapShown: !document.getElementById('cgTreeBox').classList.contains('hidden'),
                 olHidden: document.getElementById('cgOutlineBox').classList.contains('hidden') }; })()`);
    chk('T9-07 切回地图复位', back.mapShown === true && back.olHidden === true, JSON.stringify(back));

    await sleep(500);
    const f = await shot('e:/LLM/LectureLearnLoop/design/walkthrough/course_map_alearn_v2.jpg');
    console.log('shot:', f);

    const ok = FAIL === 0;
    console.log('RESULT: ' + (ok ? 'PASS' : 'FAIL') + ' (' + PASS + '/' + (PASS + FAIL) + ')');
    close();
    process.exit(ok ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
