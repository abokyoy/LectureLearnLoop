// 学页 Vditor 编辑闭环断言：挂载/镜像/贴图入库/保存落盘/预览解析/还原校验
const http = require('http');
const fs = require('fs');
module.paths.push('e:/LLM/LectureLearnLoop/desktop/node_modules');
const WebSocket = require('ws');
const OUT = 'e:/LLM/LectureLearnLoop/server/logs/_ocn_assert.json';
const TEST_FILE = 'E:\\LLM\\LectureLearnLoop\\server\\data\\vault\\5b22ff93dcc5\\1111\\最易懂的数据库事务的四种隔离级别知识.md';
const BACKUP = 'e:/LLM/LectureLearnLoop/server/logs/_note_restore_src.md';
const SHOT_DIR = 'e:/LLM/LectureLearnLoop/server/data/vault/5b22ff93dcc5/截图';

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
            const to = setTimeout(() => { ws.removeListener('message', h); reject(new Error('EVAL_TIMEOUT@' + PHASE + ' :: ' + expression.slice(0, 70))); }, 30000);
            const h = (buf) => {
                const m = JSON.parse(buf.toString());
                if (m.id === id) {
                    clearTimeout(to);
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
let PHASE = 'init';
function step(p) { PHASE = p; fs.writeFileSync(OUT, JSON.stringify({ progress: p, at: new Date().toISOString(), results }, null, 2)); }
const sleep = (s) => new Promise(r => setTimeout(r, s * 1000));

const results = [];
function assert(name, ok, detail) {
    results.push({ name, ok: !!ok, detail: detail === undefined ? null : detail });
}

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
    // 全局看门狗：任何无超时 await 卡死，210s 后按当前 PHASE 归因退出
    const watchdog = setTimeout(() => {
        fs.writeFileSync(OUT, JSON.stringify({ fatal: 'WATCHDOG_STUCK@' + PHASE, results }, null, 2));
        console.log('WATCHDOG_STUCK@' + PHASE);
        process.exit(3);
    }, 210000);
    const shots = [];
    const targets = await getTargets();
    const page = targets.find(t => t.type === 'page' && /6001|localhost/.test(t.url)) || targets.find(t => t.type === 'page');
    const ws = new WebSocket(page.webSocketDebuggerUrl, { perMessageDeflate: false });
    await new Promise((res, rej) => { ws.on('open', res); ws.on('error', rej); });
    const ev = makeEval(ws);
    // 自动接受/关闭 JS 原生弹窗（alert 会阻塞 renderer 导致 eval 永久挂起）
    ws.on('message', (buf) => {
        let m; try { m = JSON.parse(buf.toString()); } catch (e) { return; }
        if (m.method === 'Page.javascriptDialogOpening') {
            results.push({ name: 'DIALOG', ok: false, detail: m.params && m.params.message });
            ws.send(JSON.stringify({ id: ++mid, method: 'Page.handleJavaScriptDialog', params: { accept: true } }));
        }
    });
    ws.send(JSON.stringify({ id: ++mid, method: 'Page.enable' }));

    // 前置：还原基线 + 记录贴图目录现状
    fs.copyFileSync(BACKUP, TEST_FILE);
    const baseContent = fs.readFileSync(TEST_FILE, 'utf8');
    const shotsBefore = new Set(fs.existsSync(SHOT_DIR) ? fs.readdirSync(SHOT_DIR) : []);

    await ev("location.reload(); 'ok'", false);
    step('reload');
    await sleep(3);
    await until(ev, "document.readyState === 'complete' && typeof window.handleMenuClick === 'function'", 30);
    await ev("handleMenuClick('online_course_notes'); 'go'", false);
    await until(ev, "!!document.getElementById('note-editor-mount') && !!document.getElementById('file-tree')", 30);
    await sleep(2);

    // A0：遗留自测已彻底移除
    assert('A0 遗留自测testButtonFunctions已移除', await ev("typeof window.testButtonFunctions === 'undefined'"));

    await ev(`(function(){ var inst=$('#file-tree').jstree(true); inst.get_node('#').children.forEach(function(id){ try{ inst.open_node(id); }catch(e){} }); return 1; })()`);
    await sleep(2);
    await ev(`(function(){
        var lis = Array.prototype.slice.call(document.querySelectorAll('#file-tree .jstree-node')).filter(function(li){ var a=li.querySelector(':scope > .jstree-anchor'); return a && /最易懂.*\\.md\\s*$/i.test(a.textContent.trim()); });
        if (lis.length) lis[0].querySelector(':scope > .jstree-anchor').click();
        return lis.length;
    })()`);
    await until(ev, "(function(){return !!window.currentFilePath && document.getElementById('preview-content').textContent.length>50;})()", 25);

    // A1：进编辑态 → Vditor 挂载、内容完整、textarea 隐藏
    step('A1');
    await ev("switchToEdit(); 'go'", false);
    await until(ev, "(function(){var m=document.getElementById('note-editor-mount');return m.classList.contains('vditor') && !m.classList.contains('hidden') && !!m.__vd && m.__vd.vditor && m.__vd.vditor.ir && m.__vd.vditor.ir.element && m.__vd.vditor.ir.element.textContent.length>100;})()", 20);
    const s1 = await ev(`(function(){
        var m=document.getElementById('note-editor-mount'), ec=document.getElementById('edit-content');
        var inner=m.__vd.vditor.ir.element; // IR 模式内容面板：不能用 querySelector('.vditor-reset')，会命中空的 wysiwyg 面板
        return { mountHidden:m.classList.contains('hidden'), taHidden:ec.classList.contains('hidden'),
            taLen:ec.value.length, innerLen: inner?inner.textContent.length:0,
            toolbar:m.querySelectorAll('.vditor-toolbar .vditor-tooltipped').length };
    })()`);
    assert('A1 编辑器挂载+内容渲染', s1 && !s1.mountHidden && s1.taHidden && s1.innerLen > 100 && s1.toolbar === 15, s1);

    // A2：桥接插入 → 镜像到数据层 + 脏指示
    step('A2');
    await ev("window.NoteEdBridge.insertAtCursor('\\n断言插入ABC\\n'); 'go'", false);
    await sleep(1.5);
    const s2 = await ev("(function(){ var ec=document.getElementById('edit-content'); return { mirror: ec.value.indexOf('断言插入ABC')>=0, dirty: !document.getElementById('unsaved-indicator').classList.contains('hidden') }; })()");
    assert('A2 编辑镜像回数据层+脏指示', s2 && s2.mirror && s2.dirty, s2);

    // A3：模拟贴图粘贴 → 上传入库为路径引用（非 base64）
    step('A3');
    await ev(`(function(){
        var cv=document.createElement('canvas'); cv.width=60; cv.height=40;
        var cx=cv.getContext('2d'); cx.fillStyle='#4f9d69'; cx.fillRect(0,0,60,40);
        return cv.toDataURL('image/png');
    })()`).then(async (dataUrl) => {
        const pasteRes = await ev(`(function(){
            var b64=${JSON.stringify(dataUrl)};
            var bin=atob(b64.split(',')[1]); var arr=new Uint8Array(bin.length);
            for(var i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);
            var file=new File([arr],'pasted.png',{type:'image/png'});
            var m=document.getElementById('note-editor-mount');
            var inner=m.__vd.vditor.ir.element; // 贴图 paste 必须派发到 IR 面板本体
            try { m.__vd.focus(); } catch(e){}
            var ce=new ClipboardEvent('paste',{bubbles:true,cancelable:true});
            Object.defineProperty(ce,'clipboardData',{value:{files:[file],items:[{kind:'file',type:'image/png',getAsFile:function(){return file;}}],types:['Files'],getData:function(){return '';},setData:function(){}}});
            inner.dispatchEvent(ce);
            return 'dispatched';
        })()`);
        shots.push(['paste', pasteRes]);
        await sleep(4); // 等 FileReader + fetch 上传 + insertMD + 去抖 input
        const s3 = await ev(`(function(){
            var ec=document.getElementById('edit-content');
            var m=document.getElementById('note-editor-mount');
            var inner=m.__vd.vditor.ir.element;
            var v=ec.value; var i=v.indexOf('\u622a\u56fe/');
            var mv=m.__vd.getValue(); var mi=mv.indexOf('\u622a\u56fe/');
            return { taHasImgRef: i>=0 && v.indexOf('.png', i)>=0, taHasBase64: v.indexOf('data:image')>=0,
                     innerHasImg: !!inner.querySelector('img'), editorMdHasRef: mi>=0 && mv.indexOf('.png', mi)>=0 };
        })()`);
        assert('A3 贴图粘贴→路径引用入库(无base64)', s3 && s3.taHasImgRef && !s3.taHasBase64 && s3.innerHasImg && s3.editorMdHasRef, s3);
    });

    // A4：点保存 → 落盘（含插入文本与贴图引用）
    step('A4');
    await ev("handleSaveButton(); 'go'", false);
    await sleep(3);
    let disk = fs.readFileSync(TEST_FILE, 'utf8');
    assert('A4 保存落盘（插入文本+贴图引用）', disk.indexOf('断言插入ABC') >= 0 && /截图\/[^\s)]+\.png/i.test(disk) && disk.indexOf('data:image') < 0, { len: disk.length });

    // A5：切预览 → 贴图在预览中可解析显示（img 水合成 base64）
    step('A5');
    await ev("switchToPreview(); 'go'", false);
    await until(ev, "(function(){var p=document.getElementById('preview-content');return !p.classList.contains('hidden') && p.querySelector('img');})()", 15);
    const s5 = await ev(`(function(){
        var imgs=Array.prototype.slice.call(document.getElementById('preview-content').querySelectorAll('img'));
        return imgs.map(function(im){ return { srcHead:(im.getAttribute('src')||'').slice(0,30), ok: im.naturalWidth>0 }; });
    })()`);
    assert('A5 预览态贴图解析显示', s5 && s5.some(function (x) { return x.ok; }), s5);

    // A6：再进编辑态 → 图片仍是路径引用（水合不污染入库值）
    step('A6');
    await ev("switchToEdit(); 'go'", false);
    await until(ev, "(function(){var m=document.getElementById('note-editor-mount');return !m.classList.contains('hidden') && m.__vd.vditor.ir.element.querySelector('img');})()", 15);
    await sleep(1);
    const s6 = await ev("(function(){ var v=document.getElementById('note-editor-mount').__vd.getValue(); var i=v.indexOf('\u622a\u56fe/'); return { mdRef: i>=0 && v.indexOf('.png', i)>=0, noBase64: v.indexOf('data:image')<0 }; })()");
    assert('A6 编辑器取值为路径引用（base64 保护）', s6 && s6.mdRef && s6.noBase64, s6);

    // A7：空编辑点预览不弹保存不脏（新镜像守卫）——先还原编辑态基线：直接置脏为 false 再观察
    step('A7');
    const s7 = await ev(`(function(){
        var m=document.getElementById('note-editor-mount');
        var before=document.getElementById('unsaved-indicator').classList.contains('hidden');
        window.NoteEdBridge.mirror(); // 无改动强制冲刷：应无 dispatch（同值早退）
        var after=document.getElementById('unsaved-indicator').classList.contains('hidden');
        return { hiddenSame: before===after };
    })()`);
    assert('A7 无改动冲刷不虚标脏', s7 && s7.hiddenSame, s7);

    // A9：内容超长时编辑器可垂直滚动（用户验收 2026-10-10：无滚轴 bug 回归防护）
    step('A9');
    const s9 = await ev(`(function(){
        var m=document.getElementById('note-editor-mount');
        var ed=m.__vd.vditor.element;
        var cands=[ed, m.querySelector('.vditor-content'), m.querySelector('.vditor-ir'), m.__vd.vditor.ir.element];
        var scrollable=null;
        cands.forEach(function(c){ if(!c||scrollable) return;
            var o=getComputedStyle(c).overflowY;
            if((o==='auto'||o==='scroll') && c.scrollHeight>c.clientHeight+20) scrollable={cls:c.className, oy:o, sh:c.scrollHeight, ch:c.clientHeight};
        });
        var okScroll=false;
        if(scrollable){
            var el=null; cands.forEach(function(c){ if(el) return; if(el===null && scrollable.cls===c.className) el=c; });
            el.scrollTop=999999; okScroll=el.scrollTop>0; el.scrollTop=0;
        }
        return { editorFills: Math.abs(ed.clientHeight - document.getElementById('document-area').clientHeight) < ed.clientHeight,
                 scrollable: scrollable, okScroll: okScroll };
    })()`);
    assert('A9 内容超长可垂直滚动', s9 && s9.scrollable && s9.okScroll, s9);

    // A8：截图存档（编辑态 + 预览态）
    step('A8');
    async function shot(name) {
        const r = await new Promise((res) => {
            const id = ++mid;
            const to = setTimeout(() => { ws.removeListener('message', h); res(null); }, 15000);
            const h = (buf) => { const m = JSON.parse(buf.toString()); if (m.id === id) { clearTimeout(to); ws.removeListener('message', h); res(m.result); } };
            ws.on('message', h);
            ws.send(JSON.stringify({ id, method: 'Page.captureScreenshot', params: { format: 'png' } }));
        });
        if (r && r.data) { fs.writeFileSync('e:/LLM/LectureLearnLoop/design/walkthrough/' + name + '.png', Buffer.from(r.data, 'base64')); }
    }
    await shot('b10_ocn_edit_vditor');
    await ev("switchToPreview(); 'go'", false);
    await sleep(3);
    await shot('b10_ocn_preview_img');

    // Z：还原测试文件基线 + 校验；识别本次新增贴图便于清理
    fs.copyFileSync(BACKUP, TEST_FILE);
    disk = fs.readFileSync(TEST_FILE, 'utf8');
    assert('Z 测试文件还原一致', disk === baseContent, { diskLen: disk.length, baseLen: baseContent.length });
    const newShots = fs.existsSync(SHOT_DIR) ? fs.readdirSync(SHOT_DIR).filter(f => !shotsBefore.has(f)) : [];

    fs.writeFileSync(OUT, JSON.stringify({ results, newShots, paste: shots }, null, 2));
    const fails = results.filter(r => !r.ok);
    clearTimeout(watchdog);
    console.log('TOTAL=' + results.length + ' PASS=' + (results.length - fails.length) + ' FAIL=' + fails.length);
    fails.forEach(f => console.log('FAIL: ' + f.name + ' :: ' + JSON.stringify(f.detail)));
    ws.close();
})().catch(e => {
    fs.writeFileSync(OUT, JSON.stringify({ fatal: 'FATAL@' + PHASE + ' :: ' + e.message, stack: (e.stack || '').slice(0, 500), results }, null, 2));
    console.log('FATAL@' + PHASE + ' ' + e.message);
    process.exit(2);
});
