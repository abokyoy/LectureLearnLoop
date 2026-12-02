// 在复现脚本留下的"线性空白"状态上，直接 try-catch 调 renderLearningPath 抓异常栈
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
(async () => {
    const targets = await new Promise((res, rej) => {
        http.get('http://127.0.0.1:9222/json', r => { let b = ''; r.on('data', d => b += d); r.on('end', () => res(JSON.parse(b))); }).on('error', rej);
    });
    const page = targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    let mid = 0;
    const ev = (expr) => new Promise((resolve, reject) => {
        const id = ++mid;
        const h = (buf) => {
            const m = JSON.parse(buf.toString());
            if (m.id === id) { ws.removeListener('message', h); if (m.error) reject(new Error(JSON.stringify(m.error))); else resolve(m.result && m.result.result ? m.result.result.value : undefined); }
        };
        ws.on('message', h);
        ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression: expr, returnByValue: true } }));
    });
    const inner = "try { renderLearningPath(); 'NO-THROW'; } catch(e) { (e.message || String(e)) + ' || ' + String(e.stack || '').slice(0, 700); }";
    const wrap = "(function(){var fs=Array.from(document.querySelectorAll('iframe'));" +
        "var f=fs.find(x=>{try{return x.contentDocument&&x.contentDocument.getElementById('mindmapPage')}catch(e){return false}});" +
        "if(!f) return 'no iframe'; return f.contentWindow.eval(" + JSON.stringify(inner) + ");})()";
    const r = await ev(wrap);
    console.log('CATCH:', r);
    ws.close();
    process.exit(0);
})().catch(e => { console.error('ERR', e.message); process.exit(2); });
