// 学页 Vditor 接入冒烟探针 v2：进学页 → 展开1111 → 点md → switchToEdit → 编辑器/镜像状态
const http = require('http');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
const fs = require('fs');
const OUT = 'e:/LLM/LectureLearnLoop/server/logs/_ocn_smoke.json';

function getTargets() {
    return new Promise((res, rej) => {
        http.get('http://127.0.0.1:9222/json', r => { let b = ''; r.on('data', d => b += d); r.on('end', () => res(JSON.parse(b))); }).on('error', rej);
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
                    else if (m.result && m.result.exceptionDetails) reject(new Error('page-err: ' + JSON.stringify(m.result.exceptionDetails).slice(0, 500)));
                    else resolve(m.result && m.result.result ? m.result.result.value : undefined);
                }
            };
            ws.on('message', h);
            ws.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: awaitP } }));
        });
    };
}
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));
async function until(ev, expr, t) {
    const t0 = Date.now();
    for (;;) {
        let v = null; try { v = await ev(expr); } catch (e) { v = null; }
        if (v) return v;
        if (Date.now() - t0 > t * 1000) return false;
        await sleep(1);
    }
}

(async () => {
    const log = {};
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);

    await ev("location.reload(); 'ok'", false);
    await sleep(3);
    await until(ev, "document.readyState === 'complete' && typeof window.handleMenuClick === 'function'", 30);
    await ev("handleMenuClick('online_course_notes'); 'go'", false);
    await until(ev, "!!document.getElementById('note-editor-mount') && !!document.getElementById('file-tree')", 30);
    await sleep(2);
    log.vditorAfterFrag = await ev("typeof window.Vditor + '|' + typeof window.NoteVditor");

    // 展开树根并找文件夹：open_node 全部一级节点
    log.treeOpen = await ev(`(function(){
        var inst = window.$ ? $('#file-tree').jstree(true) : null;
        if (!inst) return 'NO_INST';
        var roots = inst.get_node('#').children;
        roots.forEach(function(id){ try{ inst.open_node(id); }catch(e){} });
        return 'opened:' + roots.length;
    })()`);
    await sleep(3);
    log.mdNodes = await ev(`Array.prototype.slice.call(document.querySelectorAll('#file-tree .jstree-node')).filter(function(li){ var a=li.querySelector(':scope > .jstree-anchor'); return a && /\\.md\\s*$/i.test(a.textContent.trim()); }).slice(0,5).map(function(li){ var a=li.querySelector(':scope > .jstree-anchor'); return {id: li.id, name: a.textContent.trim(), leaf: li.className.indexOf('jstree-leaf')>=0}; })`);

    // 选第一个 md 节点点击
    const clicked = await ev(`(function(){
        var lis = Array.prototype.slice.call(document.querySelectorAll('#file-tree .jstree-node')).filter(function(li){ var a=li.querySelector(':scope > .jstree-anchor'); return a && /\\.md\\s*$/i.test(a.textContent.trim()); });
        if (!lis.length) return 'NO_MD';
        var a = lis[0].querySelector(':scope > .jstree-anchor');
        a.click();
        return { id: lis[0].id, name: a.textContent.trim() };
    })()`);
    log.clicked = clicked;
    if (clicked && clicked.id) {
        // 等真实内容加载完：currentFilePath 已设 + 预览非占位（长度>50）
        await until(ev, "(function(){return !!window.currentFilePath && document.getElementById('preview-content').textContent.length>50;})()", 25);
        log.currentFilePath = await ev("window.currentFilePath || '(unset)'");
        log.previewLen = await ev("document.getElementById('preview-content').textContent.length");
        // 进编辑态
        await ev("switchToEdit(); 'go'", false);
        const edOk = await until(ev, "(function(){var m=document.getElementById('note-editor-mount');return m.classList.contains('vditor') && !m.classList.contains('hidden');})()", 20);
        log.editorMounted = !!edOk;
        await sleep(1);
        log.editState = await ev(`(function(){
            var m=document.getElementById('note-editor-mount'), ec=document.getElementById('edit-content');
            var vd=m.__vd;
            return {
                mountHidden: m.classList.contains('hidden'),
                taHidden: ec.classList.contains('hidden'),
                taDisplayNone: getComputedStyle(ec).display,
                vdHasInst: !!vd,
                irContent: !!m.querySelector('.vditor-ir .vditor-reset'),
                contentSample: (m.querySelector('.vditor-reset')||{}).textContent ? m.querySelector('.vditor-reset').textContent.slice(0,60) : null,
                taValueLen: ec.value.length,
                mountRectH: m.getBoundingClientRect().height,
                toolbarBtns: m.querySelectorAll('.vditor-toolbar .vditor-tooltipped').length,
                mountOverflow: getComputedStyle(m).overflow
            };
        })()`);
        // 编辑态下通过桥接插入，验证镜像（pending 队列/去抖 input 均需异步等待）
        const preSnapshot = await ev("document.getElementById('edit-content').value");
        await ev("window.NoteEdBridge.insertAtCursor('\\n镜像测试XYZ\\n'); 'ok'", false);
        await sleep(2.5);
        log.afterType = await ev(`(function(){
            var ec=document.getElementById('edit-content');
            return { taContainsMirror: ec.value.indexOf('镜像测试XYZ')>=0, taLen: ec.value.length, unsavedShown: !document.getElementById('unsaved-indicator').classList.contains('hidden') };
        })()`);
        // 验证不再被遗留自测/定时器收起：驻留 6s 后编辑器仍在显示态
        await sleep(6);
        log.stillShownAfter6s = await ev("(function(){var m=document.getElementById('note-editor-mount');return !m.classList.contains('hidden') && m.classList.contains('vditor');})()");
        // 收尾：用原文还原编辑器+数据层（show 内部 suppress 镜像），再切预览；内容与 originalContent 一致 → 不触发保存，测试文件零污染
        log.restore = await ev("(function(){ window.NoteEdBridge.show(" + JSON.stringify(preSnapshot) + "); return document.getElementById('edit-content').value.length; })()");
        await sleep(1);
        await ev("switchToPreview(); 'go'", false);
        await sleep(2);
        log.cleanup = await ev("(function(){ var ec=document.getElementById('edit-content'); return { taLen: ec.value.length, previewShown: !document.getElementById('preview-content').classList.contains('hidden'), mountHidden: document.getElementById('note-editor-mount').classList.contains('hidden') }; })()");
    }
    fs.writeFileSync(OUT, JSON.stringify(log, null, 2));
    console.log('DONE');
    ws.close();
})().catch(e => { fs.writeFileSync(OUT, JSON.stringify({ fatal: e.message, stack: (e.stack || '').slice(0, 500) }, null, 2)); console.log('FATAL ' + e.message); process.exit(2); });
