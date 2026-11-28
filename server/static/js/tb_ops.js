/* tb_ops.js — 板书 ops 剧本前端渲染器（Sitor 借鉴轮 Phase 1，2026-11-23）
 *
 * 定位：原理图 ops 轨（board_ops.py 校验通过的纯数据剧本）的**固定渲染器**。
 * LLM 不再写 JS——本文件产出一个自包含 HTML 舞台文档（数据内联 + 我们手写的
 * 确定性渲染代码），宿主把它当 canvas_html 同款走 simDoc(srcdoc + sandbox=
 * allow-scripts) 挂载，mc-step 推步协议原样消费（宿主三份链零改动）。
 * DOM 引用闸/JS 语法闸在此轨整体退役：页面 JS 是人写的，不是模型写的。
 *
 * 消费契约 = board_ops.validate 的规范化输出（改一边必改另一边）：
 *   {title, steps:[{caption,narration,checkpoint?}], ops:[{id,step,op,data}]}
 *   op ∈ text/line/path/ellipse/math/erase；坐标空间 viewBox 0 0 1000 600。
 *
 * checkpoint 分支板书（Sitor 借鉴轮 Phase 3）：宿主另发 {t:'mc-branch',s,w}
 * 消息，本渲染器从内联 M.ck[s] 取对应分支动作逐笔画出（只内联分支 ops，
 * 题面/选项/答案留在宿主与服务端——答案永不进沙箱 iframe）；run 的 id 存在
 * 即跳过天然防重发重画。
 *
 * 逐笔观感（Phase 0 纪律的固定实现）：线/路径/椭圆 pathLength=1 + dashoffset
 * transition 逐条绘出（目标步内错开 120ms，途经步瞬时补齐），文字/公式
 * opacity 淡入，erase 淡出隐藏；回退/跳级=按列表序瞬时重放再动画目标步；
 * 标题逐字走 window.__hw（宿主 simDoc 注入 extra 时），无笔画数据自动留普通文字。
 */
(function (global) {
    'use strict';

    var W = 1000, H = 600;   // 与 board_ops.W/H 同值（viewBox 空间）

    // 内联 JSON 防 </script> 截断：全部 < 转 \u003c（字符串字面量还原样等价）
    function js(v) {
        return JSON.stringify(v).replace(/</g, '\\u003c');
    }

    // checkpoint 分支动作内联（Phase 3）：只取 right_ops/wrong_ops 的画法数据——
    // 答题状态（done/correct）不进本文档串，判分不会导致 iframe 重挂断画
    function ckModel(a) {
        var ck = {};
        (a.steps || []).forEach(function (s, i) {
            var c = s && s.checkpoint;
            if (!c) return;
            var pick = function (lst) {
                return (lst || []).map(function (o) {
                    return { id: String(o.id), op: String(o.op), data: o.data || {} };
                });
            };
            ck[i] = { right: pick(c.right_ops), wrong: pick(c.wrong_ops) };
        });
        return ck;
    }

    // 舞台文档（extra 注入位由宿主 simDoc(html, extra) 在 </head> 前拼笔画脚本）
    function doc(anim) {
        var a = anim || {};
        var model = {
            title: String(a.title || ''),
            steps: (a.steps || []).map(function (s) {
                return { caption: String((s && s.caption) || '') };
            }),
            ops: (a.ops || []).map(function (o) {
                return { id: String(o.id), step: o.step | 0, op: String(o.op), data: o.data || {} };
            }),
            ck: ckModel(a)
        };
        return '<!DOCTYPE html><html><head><meta charset="utf-8"><style>' +
            ':root{--ink:#22324a;--acc:#0e7ea8;--paper:#fbfdff}' +
            'html,body{margin:0;background:var(--paper);' +
            'font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:var(--ink)}' +
            '#tl{display:flex;justify-content:center;gap:6px;padding:14px 0 2px;flex-wrap:wrap}' +
            '#tl span{display:inline-block;width:1.2em;height:1.2em;font-size:34px;line-height:1.2em;' +
            'text-align:center;color:var(--ink)}' +
            '#cv{display:block;width:100%;height:auto}' +
            '.dr{stroke-dasharray:1;stroke-dashoffset:1;transition:stroke-dashoffset .7s ease-out}' +
            '.fi{opacity:0;transition:opacity .5s}' +
            '.er{transition:opacity .35s}' +
            '#cap{margin:6px auto 12px;max-width:92%;text-align:center;font-size:15px;' +
            'color:var(--acc);min-height:1.5em}' +
            '</style></head><body>' +
            '<div id="tl"></div>' +
            '<svg id="cv" viewBox="0 0 ' + W + ' ' + H + '"></svg>' +
            '<div id="cap"></div>' +
            '<scr' + 'ipt>(function(){' +
            'var M=' + js(model) + ';' +
            'var NS="http://www.w3.org/2000/svg",svg=document.getElementById("cv"),' +
            'cap=document.getElementById("cap"),cur=-1;' +
            // ---- 标题逐字：普通文字先占位，有 __hw（宿主注入笔画数据）则逐笔改写
            'var T=M.title,tl=document.getElementById("tl");' +
            'for(var k=0;k<T.length;k++){var sp=document.createElement("span");' +
            'sp.textContent=T[k]===" "?"\\u00a0":T[k];tl.appendChild(sp);}' +
            'function writeTitle(){var es=tl.children,n=0;' +
            'if(!window.__hw)return;' +
            'for(var k=0;k<es.length&&k<T.length;k++){if(T[k]===" ")continue;' +
            'if(__hw(es[k],T[k],n*0.45))n++;}}' +
            // ---- 基础件
            'function mk(tag,at){var e=document.createElementNS(NS,tag);' +
            'for(var k in at)e.setAttribute(k,at[k]);return e;}' +
            'function ink(d){return d.c||"var(--ink)";}' +
            'function heads(x1,y1,x2,y2){var L=18,a=Math.atan2(y2-y1,x2-x1),o=[];' +
            'for(var s=-1;s<=1;s+=2){var b=a+s*0.42;' +
            'o.push([x2,y2,x2-L*Math.cos(b),y2-L*Math.sin(b)]);}return o;}' +
            // ---- 单 op 执行：instant=1 无动画（重放途经），否则 delay 错峰逐笔
            'function run(o,instant,delay){' +
            'if(document.getElementById("g_"+o.id))return;' +
            'var d=o.data,g;' +
            'if(o.op==="erase"){var ids=d.ids||[];' +
            'for(var i=0;i<ids.length;i++){var x=document.getElementById("g_"+ids[i]);' +
            'if(x){if(instant){x.style.display="none";}' +
            'else{x.classList.add("er");x.style.opacity=0;}}}return;}' +
            'g=mk("g",{id:"g_"+o.id});' +
            'if(o.op==="text"||o.op==="math"){' +
            'var t=mk("text",{x:d.x,y:d.y,"font-size":d.size||(o.op==="math"?26:24),' +
            '"text-anchor":"middle","dominant-baseline":"middle",fill:ink(d)});' +
            'if(o.op==="math"){t.setAttribute("font-style","italic");' +
            't.setAttribute("font-family","Georgia,serif");}' +
            't.textContent=d.t;g.appendChild(t);svg.appendChild(g);' +
            'if(!instant){g.setAttribute("class","fi");g.style.transitionDelay=delay+"s";' +
            'requestAnimationFrame(function(){requestAnimationFrame(function(){g.style.opacity=1;});});}' +
            'return;}' +
            'var es=[];' +
            'if(o.op==="line"){' +
            'es.push(mk("line",{x1:d.x1,y1:d.y1,x2:d.x2,y2:d.y2}));' +
            'if(d.arrow&1){heads(d.x2,d.y2,d.x1,d.y1).forEach(function(q){' +
            'es.push(mk("line",{x1:q[0],y1:q[1],x2:q[2],y2:q[3]}));});}' +
            'if(d.arrow&2){heads(d.x1,d.y1,d.x2,d.y2).forEach(function(q){' +
            'es.push(mk("line",{x1:q[0],y1:q[1],x2:q[2],y2:q[3]}));});}' +
            '}else if(o.op==="path"){es.push(mk("path",{d:d.d}));}' +
            'else{es.push(mk("ellipse",{cx:d.cx,cy:d.cy,rx:d.rx,ry:d.ry}));}' +
            'for(var i=0;i<es.length;i++){var e=es[i];' +
            'e.setAttribute("stroke",ink(d));e.setAttribute("stroke-width",d.w||3);' +
            'e.setAttribute("fill",((o.op==="path"||o.op==="ellipse")&&d.fill&&d.fill!=="none")?d.fill:"none");' +
            'e.setAttribute("stroke-linecap","round");e.setAttribute("pathLength","1");' +
            'if(!instant){e.setAttribute("class","dr");e.style.transitionDelay=delay+"s";}' +
            'g.appendChild(e);}' +
            'svg.appendChild(g);' +
            'if(!instant){requestAnimationFrame(function(){requestAnimationFrame(function(){' +
            'var ps=g.getElementsByTagName("*");' +
            'for(var i=0;i<ps.length;i++)ps[i].style.strokeDashoffset=0;});});}' +
            '}' +
            // ---- 步序控制：前进=途经步瞬时+目标步动画；回退=清空按列表序重放
            //（校验闸保证 erase 只引用列表中已出现的 id，按序重放依赖天然成立）
            'function goto(i){' +
            'if(i===cur)return;' +
            'var back=i<cur,k=0;' +
            'if(back){svg.innerHTML="";}' +
            'for(var j=0;j<M.ops.length;j++){var o=M.ops[j];' +
            'if(o.step>i)continue;' +
            'if(!back&&o.step<=cur)continue;' +
            'var anim=(o.step===i);' +
            'run(o,anim?0:1,anim?0.12*k:0);' +
            'if(anim)k++;}' +
            'cur=i;' +
            'cap.textContent=(M.steps[i]&&M.steps[i].caption)||"";' +
            '}' +
            'window.addEventListener("message",function(e){var m=e&&e.data;' +
            'if(!m)return;' +
            'if(m.t==="mc-step"){var i=m.i|0;' +
            'goto(i<0?0:(m.n!=null&&i>=m.n?m.n-1:i));return;}' +
            // 分支板书（Phase 3）：宿主判分后告知走哪侧；重复重发由 run 的 id 闸幂等
            'if(m.t==="mc-branch"){var B=M.ck[m.s|0];' +
            'var L=B&&(m.w==="wrong"?B.wrong:B.right);' +
            'if(L)for(var k=0;k<L.length;k++)run(L[k],0,0.12*k);}});' +
            'writeTitle();' +
            '})();</scr' + 'ipt></body></html>';
    }

    global.TBOps = { doc: doc, W: W, H: H };
})(window);
