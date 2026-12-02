// 课程题目公式渲染断言：renderQuiz 题干/选项走 KaTeX 管线（用户报障：$\frac{...}$ 原样显示不渲染）
// 用法：LL_SERVER=http://127.0.0.1:9992 node _cg_quiz_math_assert.js
const fs = require('fs');
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
const BASE = process.env.LL_SERVER || 'http://127.0.0.1:5010';
const CDP = 'http://127.0.0.1:9333/json';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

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
let fails = 0;
function chk(name, ok, info) {
    console.log((ok ? '[PASS] ' : '[FAIL] ') + name + (ok ? '' : '  info=' + String(JSON.stringify(info)).slice(0, 300)));
    if (!ok) fails++;
}
(async () => {
    const U = 'cgqmath_' + Date.now().toString().slice(-6);
    const reg = await httpPost(BASE + '/api/auth/register', { username: U, password: 'Pass1234' });
    if (!reg || !reg.success) throw new Error('register failed: ' + JSON.stringify(reg));
    const TOKEN = reg.data.token;
    let page = null;
    for (let i = 0; i < 40 && !page; i++) {
        try { page = (await getJSON(CDP)).find(t => t.type === 'page' && /9992|5010|about:blank|learn_goals/.test(t.url)); } catch (e) {}
        if (!page) await sleep(500);
    }
    if (!page) throw new Error('no cdp page');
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
    const evalJs = async (expression, awaitPromise = true) => {
        const r = await send('Runtime.evaluate', { expression, awaitPromise, returnByValue: true });
        if (r.exceptionDetails) throw new Error('page exception: ' + ((r.exceptionDetails.exception && r.exceptionDetails.exception.description) || r.exceptionDetails.text));
        return r.result.value;
    };
    await send('Page.enable');
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
    await evalJs("window.stop(); null", false).catch(() => {});
    await evalJs(`location.href=${JSON.stringify(BASE + '/')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.handleMenuClick === 'function'")) break; await sleep(1000); }
    await evalJs(`localStorage.setItem('ll_token', ${JSON.stringify(TOKEN)}); 'ok'`, false);
    await evalJs(`location.href=${JSON.stringify(BASE + '/learn_goals')}; 'ok'`, false);
    for (let i = 0; i < 30; i++) { if (await evalJs("typeof window.renderQuiz === 'function'")) break; await sleep(1000); }
    chk('Q0 renderQuiz 已暴露', await evalJs("typeof window.renderQuiz === 'function'"));

    // 用户原报障题面（反斜杠在 JS 字符串里双写，模拟后端 JSON 解出的真实文本）
    const PACK = {
        questions: [{
            stem: '某神经网络最后一层输出 $\\hat{y}$，损失为 $L$。反向传播中，隐层第 $l$ 层参数 $W^{(l)}$ 的梯度计算依赖于什么？',
            options: [
                '仅依赖于 $L$ 对最后一层输出的梯度',
                '仅依赖于该层激活值',
                '利用链式法则，将损失对输出的梯度逐层乘以各层激活函数导数与权重，得到 $\\frac{\\partial L}{\\partial W^{(l)}}$',
                '依赖于学习率的大小'
            ]
        }]
    };
    const inj = await evalJs(`(function(){
        var old = document.getElementById('cgqMathHost'); if (old) old.remove();
        var host = document.createElement('div');
        host.id = 'cgqMathHost';
        host.style.cssText = 'position:fixed;left:280px;top:80px;width:720px;z-index:99999;background:#fff;border:1px solid #ddd;border-radius:12px;padding:16px;';
        document.body.appendChild(host);
        window.renderQuiz(host, JSON.parse(${JSON.stringify(JSON.stringify(PACK))}), function(){});
        var d = host;
        return {
            katex: d.querySelectorAll('.katex').length,
            fracRendered: !!Array.from(d.querySelectorAll('.katex')).find(function(k){ return (k.textContent||'').indexOf('∂') >= 0; }),
            rawFracLeft: (d.innerText || '').indexOf('\\frac') >= 0,
            rawDollarLeft: (d.innerText || '').indexOf('$') >= 0,
            radios: d.querySelectorAll('input[type=radio]').length,
            submitBtn: !!d.querySelector('#cgQuizSubmitBtn')
        };
    })()`);
    chk('Q1 KaTeX 节点渲染(>=6 处公式)', inj.katex >= 6, inj);
    chk('Q2 \\frac{\\partial L}{\\partial W^{(l)}} 渲染出偏导符号', inj.fracRendered === true, inj);
    chk('Q3 页面无 \\frac 源码残留', inj.rawFracLeft === false, inj);
    chk('Q4 页面无 $ 定界符残留', inj.rawDollarLeft === false, inj);
    chk('Q5 答题交互完好(radio=4 交卷按钮在)', inj.radios === 4 && inj.submitBtn === true, inj);

    await sleep(400);
    const shot = await send('Page.captureScreenshot', { format: 'jpeg', quality: 75 });
    fs.writeFileSync('e:/LLM/LectureLearnLoop/design/walkthrough/course_quiz_math.jpg', Buffer.from(shot.data, 'base64'));
    console.log('SHOT: design/walkthrough/course_quiz_math.jpg user=' + U);
    // 清理测试用户（登录接口删不掉自己，留注册痕迹隔离在独立用户内；由收尾脚本统一删）
    ws.close();
    console.log(fails === 0 ? 'RESULT: PASS' : 'RESULT: FAIL ' + fails);
    process.exit(fails === 0 ? 0 : 1);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
