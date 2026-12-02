// P5 G1 快速诊断：落地页实例数、列表行、待删题残留位置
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
    return function (expression) {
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
            ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: true } }));
        });
    };
}
(async () => {
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);
    const out = await ev(`(async function(){
        var roots=[].slice.call(document.querySelectorAll('[data-pm-page="knowledge_point"]'));
        var res={url:location.pathname, rootCount:roots.length};
        res.roots=roots.map(function(r){
            var rows=r.querySelectorAll('[data-qdel]');
            var names=[];rows.forEach(function(b){var row=b.parentElement.parentElement.parentElement;var p=row.querySelector('p');names.push((p?p.textContent:'').slice(0,14));});
            return {qdel:rows.length, qedit:r.querySelectorAll('[data-qedit]').length, hasDelText:r.innerText.indexOf('P5CDP\\u5f85\\u5220\\u9898')>=0, names:names, hint:(function(){var h=r.querySelector('[data-role="hint"]');return h?h.textContent.slice(0,60):null;})()};
        });
        // 找残留文本的祖先链
        var all=document.querySelectorAll('p');
        for (var i=0;i<all.length;i++){
            if (all[i].textContent.indexOf('P5CDP\\u5f85\\u5220\\u9898')>=0){
                var chain=[],el=all[i];
                while(el&&chain.length<8){chain.push(el.tagName+'['+(el.getAttribute('data-pm-page')||el.getAttribute('data-role')||String(el.className).slice(0,24))+']');el=el.parentElement;}
                res['leak'+i]=chain.join(' < ');
                break; // 只取第一个样本
            }
        }
        var leaks=[];all.forEach(function(p){if(p.textContent.indexOf('P5CDP\\u5f85\\u5220\\u9898')>=0)leaks.push(1);});
        res.leakCount=leaks.length;
        // 泄漏卡片的完整文本（取第一个含待删题的 cl-card）
        var cards=document.querySelectorAll('.cl-card');
        for (var j=0;j<cards.length;j++){
            if (cards[j].innerText.indexOf('P5CDP\\u5f85\\u5220\\u9898')>=0){
                res.cardText=cards[j].innerText.slice(0,300);
                res.cardPrev=(cards[j].previousElementSibling&&cards[j].previousElementSibling.innerText||'').slice(0,60);
                break;
            }
        }
        return JSON.stringify(res);
    })()`);
    console.log(out);
    ws.close();
    process.exit(0);
})().catch(e => { console.error('FATAL', e); process.exit(1); });
