/* tb_glyphs.js — 汉字逐笔写标题：宿主取数 + 舞台 shim 注入（Sitor 借鉴轮 Phase 0，2026-11-23）
 *
 * 背景：舞台 iframe 是 srcdoc + sandbox="allow-scripts"（无 same-origin），
 * 内部不可 fetch 同源接口，笔画数据只能宿主取好后注入。本模块把「取数 + 渲染器
 * 源码」打成一个 <script> 串，宿主拼进 simDoc/visSimDoc 注入 srcdoc 即可。
 *
 * 用法（teacher_board.html / learn_goals.html 同款）：
 *   TBGlyphs.build(title).then(function (extra) { frame.srcdoc = simDoc(html, extra); });
 * build 永远 resolve 不 reject：拿不到数据也回带 __hw 兜底定义的脚本（返回 false
 * → 舞台侧自动降级普通文字），永不阻塞舞台挂载。同标题字符集命中缓存零往返。
 *
 * 舞台侧消费契约（与 board_explainer.build_stage_prompt 逐笔标题纪律同口径，
 * 改一边必改另一边）：
 *   var ok = window.__hw(el, ch, delaySec);  // el 为定好宽高的容器，逐笔写一字
 *   if (!ok) el.textContent = ch;            // 无数据 → 文字兜底
 * 时序：渲染器自带全局时间线（window.__hwNext），多字自动排队逐字写完，
 * delaySec 只是最早不早于的下限，消费侧算法随意传都不会齐步开写。
 * 坐标系：hanzi-writer-data 900x900 且 **Y 轴向上**（原点左下，实测「中」竖笔
 * y 从 823 写到 -10）——直接画进 SVG（Y 向下）会上下镜像，渲染器必须套
 * g[transform="translate(0,900) scale(1,-1)"] 翻正（2026-11-26 实弹「标题镜像」修复，
 * 官方 hanzi-writer 同做法）。笔色 currentColor 随页面文字色自动协调。
 */
(function (global) {
    'use strict';

    var cache = {};   // 字符集 key -> script 串（笔画文件不可变，页面生命周期内缓存安全）

    // 舞台内最小逐笔渲染器（~20 行，不引 hanzi-writer 全库——只要数据不要引擎，
    // dashoffset 逐笔显现 + 可选起始延迟错开多字，精简原则）
    var RENDERER =
        'window.__hw=function(el,ch,d0){' +
        'var g=window.__GLYPHS&&window.__GLYPHS[ch];' +
        'if(!el||!g||!g.length)return false;' +
        'd0=(typeof d0==="number"&&d0>0)?d0:0;' +
        // 全局时间线（2026-11-26 实弹反馈：所有字齐步开写很怪）：一个字必须等
        // 上一字写完再开笔——d0 只是消费侧给的最早下限，实际起笔取二者较晚；
        // 每字占地 = 笔数×0.16 + 0.3s 字间留白（末笔显现 .18s + 余量）
        'var cur=window.__hwNext||0;if(d0>cur)cur=d0;' +
        'window.__hwNext=cur+g.length*0.16+0.3;' +
        'el.innerHTML="";' +
        // 尺寸兜底（评审 m-6）：容器没定高时 svg 100%/100% 会塌缩隐形，补 1em 占位
        'if(!el.clientHeight)el.style.height="1em";' +
        'if(!el.clientWidth)el.style.width="1em";' +
        'var NS="http://www.w3.org/2000/svg";' +
        'var svg=document.createElementNS(NS,"svg");' +
        'svg.setAttribute("viewBox","0 0 900 900");svg.setAttribute("width","100%");svg.setAttribute("height","100%");' +
        'svg.style.overflow="visible";svg.style.display="block";' +
        // 数据 Y 向上 → SVG Y 向下：整组翻转，否则逐笔写出的字是镜像（实弹反馈）
        'var gr=document.createElementNS(NS,"g");' +
        'gr.setAttribute("transform","translate(0,900) scale(1,-1)");' +
        'for(var i=0;i<g.length;i++){var p=document.createElementNS(NS,"path");' +
        'p.setAttribute("d",g[i]);p.setAttribute("fill","none");' +
        'p.setAttribute("stroke","currentColor");p.setAttribute("stroke-width","52");' +
        'p.setAttribute("stroke-linecap","round");p.setAttribute("pathLength","1");' +
        'p.style.strokeDasharray=1;p.style.strokeDashoffset=1;' +
        'p.style.transition="stroke-dashoffset .18s linear";' +
        'p.style.transitionDelay=(cur+i*0.16)+"s";gr.appendChild(p);}' +
        'svg.appendChild(gr);el.appendChild(svg);' +
        'requestAnimationFrame(function(){requestAnimationFrame(function(){' +
        'var ps=svg.getElementsByTagName("path");' +
        'for(var k=0;k<ps.length;k++)ps[k].style.strokeDashoffset=0;});});' +
        'return true;};';

    function scriptFor(glyphs) {
        return '<scr' + 'ipt>window.__GLYPHS=' + JSON.stringify(glyphs || {}) + ';' +
            RENDERER + '</scr' + 'ipt>';
    }

    global.TBGlyphs = {
        // 取标题字符笔画 → Promise<script 串>（恒 resolve；无 LLAuth/失败/空标题
        // 都回兜底脚本，舞台消费侧判 false 自动降级文字）
        build: function (title) {
            var chars = [];
            try {
                chars = Array.from(new Set(String(title || '').replace(/\s+/g, '')));
            } catch (e) { chars = []; }
            chars = chars.slice(0, 20);
            if (!chars.length) return Promise.resolve(scriptFor({}));
            var key = chars.join('');
            if (cache[key]) return Promise.resolve(cache[key]);
            var req = global.LLAuth && global.LLAuth.request;
            if (!req) return Promise.resolve(scriptFor({}));
            return req('GET', '/api/board/glyphs?text=' + encodeURIComponent(key))
                .then(function (d) {
                    var s = scriptFor((d && d.glyphs) || {});
                    // 评审 m-4：只缓存成功结果；失败回兜底但不入缓存，
                    // 一次网络抖动不至于让该标题整页生命周期失去逐笔书写
                    cache[key] = s;
                    return s;
                })
                .catch(function () { return scriptFor({}); });
        }
    };
})(window);
