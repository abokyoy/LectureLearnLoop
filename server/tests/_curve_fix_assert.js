// 曲线修复验证：注入已知数据（熟练度上升 20→50→85），断言红线随点上升且线点重合、蓝线按保留度起伏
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
    console.log((ok ? 'PASS' : 'FAIL') + '  ' + name + (detail !== undefined ? '  [' + JSON.stringify(detail) + ']' : ''));
}

(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);
    // 重载后先到知识点落地页（widgets.js 由该片段加载，首页无 LLCurve）
    await ev("location.reload(); 'ok'", false);
    await sleep(3);
    for (let i = 0; i < 30; i++) {
        const rdy = await ev("document.readyState === 'complete' && typeof window.handleMenuClick === 'function'");
        if (rdy === true) break;
        await sleep(1);
    }
    await ev("localStorage.setItem('pm_pending_point', JSON.stringify({id:'1152',name:'特征',ts:Date.now()})); handleMenuClick('knowledge_point'); 'go'", false);
    for (let i = 0; i < 30; i++) {
        const has = await ev("typeof window.LLCurve !== 'undefined'");
        if (has === true) break;
        await sleep(1);
    }
    await sleep(1);

    const d = await ev(`(function(){
        var box = document.createElement('div'); document.body.appendChild(box);
        window.LLCurve.draw(box, { points: [
            {ts:'d1', mastery:20, retrievability:0.9},
            {ts:'d2', mastery:50, retrievability:0.6},
            {ts:'d3', mastery:85, retrievability:0.95}
        ], width: 320, height: 120 });
        var paths = box.querySelectorAll('path[stroke]'); // [0]=红线 [1]=蓝线（轴 path 无 stroke 属性色，第一个是轴）
        var axis = box.querySelector('path[stroke="#E5E7EB"]');
        var red = null, blue = null;
        box.querySelectorAll('path').forEach(function(p){
            if (p.getAttribute('stroke') === '#EF4444') red = p;
            if (p.getAttribute('stroke') === '#3B82F6') blue = p;
        });
        var parse = (p) => p ? p.getAttribute('d').match(/[\\d.]+,[\\d.]+/g).map(function(s){var a=s.split(',');return {x:+a[0], y:+a[1]};}) : null;
        var circles = Array.prototype.slice.call(box.querySelectorAll('circle')).map(function(c){ return +c.getAttribute('cy'); });
        var rp = parse(red), bp = parse(blue);
        var out = { redPts: rp, bluePts: bp, circleYs: circles, axisOk: !!axis };
        box.remove();
        return out;
    })()`);

    const rp = d.redPts, bp = d.bluePts, cy = d.circleYs;
    // 1) 熟练度上升 20→50→85 → 红线 y 递减（SVG y 向下，递减=视觉上上升）
    check('L1 红线为上升曲线(y递减)', rp && rp.length === 3 && rp[0].y > rp[1].y && rp[1].y > rp[2].y, rp);
    // 2) 红线三点与红点 cy 重合（线连的就是这些点，不再是镜像）
    const coincide = rp && cy.length === 3 && rp.every((p, i) => Math.abs(p.y - cy[i]) < 0.5);
    check('L2 红线穿过红点(非镜像)', coincide, { rp: rp && rp.map(p => p.y), cy });
    // 3) 蓝线按保留度 0.9→0.6→0.95 呈 V 形（先降后升：y 先大后小再大? 0.9高→y小, 0.6低→y大, 0.95→y最小）
    check('L3 蓝线随保留度起伏(中间为谷)', bp && bp.length === 3 && bp[1].y > bp[0].y && bp[1].y > bp[2].y, bp);

    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_curve_fix_result.json', JSON.stringify({ checks: R, raw: d }, null, 2));
    ws.close();
    process.exit(R.every(r => r.ok) ? 0 : 1);
})().catch(e => {
    fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_curve_fix_result.json', JSON.stringify({ fatal: String(e.stack || e), checks: R }, null, 2));
    process.exit(2);
});
