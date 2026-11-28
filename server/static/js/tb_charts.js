/* tb_charts.js — 黑板图形唯一渲染入口（四期 v0.2.2，2026-11-05）
 *
 * 输入：server/services/board_plot.py 产出的纯数据渲染契约（无 HTML、无计算）；
 * 输出：ECharts option（坐标系 + 数据系列）+ rough.js 手绘覆盖层（粉笔线条）。
 * 依赖：/static/vendor/echarts/echarts.min.js、/static/vendor/rough/rough.js
 *       均为本地引用（EXE 内嵌 + 内网离线，严禁 CDN）。
 *
 * 纪律：
 * - 本文件保持纯 ASCII（中文一律 \u 转义），与 teacher_board.html 同口径；
 * - 板书图形只此一条链路：旧自绘 SVG 分支删除后不留双实现；
 * - 前端不做任何数学：区间、采样、五数概括、回归、布局全在服务端算好；
 * - reveal=N 分批 setOption 做生长动画；mark 指认走 convertToPixel（无坐标的
 *   自动布局图型走 ECharts highlight，由 caller 决定不动激光笔）。
 *
 * API：
 *   TBCharts.ready()                      -> {echarts:bool, rough:bool}
 *   TBCharts.create(host, data, opts)     -> instance
 *   instance.reveal(n)                    分步显示（只显示 step<=n）
 *   instance.pointAt(mark)                -> {x,y}|null   客户端像素坐标（激光笔落点）
 *   instance.itemOf(mark)                 -> 名称字符串|null（自动布局图型的高亮对象）
 *   instance.seriesOf(mark)               -> 系列序号(1起)|null（系列级 mark，v0.2.7）
 *   instance.highlightSeries(n)           整组放大+其余压暗（配合 seriesOf，v0.2.7）
 *   instance.highlightItem(name) / clearHighlights()
 *   instance.toPNG(meta)                  -> dataURL      图 + 标题 + 老师讲稿烧成一张 PNG
 *   instance.resize() / instance.dispose()
 */
(function (global) {
    'use strict';

    // ---------------------------------------------------------------- 粉笔主题（集中一处）
    var INK = '#f3efe2';          // 粉笔白
    var SUB = '#cde8d9';          // 次级字色
    var FAINT = 'rgba(243,239,226,.42)';
    var AXIS = 'rgba(243,239,226,.45)';
    var GRID_LINE = 'rgba(243,239,226,.10)';
    var BG = '#1e3d2f';           // 黑板绿
    var COLORS = ['#fcd34d', '#7dd3fc', '#f9a8d4', '#6ee7b7', '#a5b4fc', '#fdba74', '#f87171', '#4ade80'];
    var FONT = 'SimHei, "Microsoft YaHei", "Segoe UI", sans-serif';
    var ANIM = 700;               // 生长动画基准时长
    var EASE = 'cubicOut';
    var ROUGH_SEED = 20261105;    // 固定种子：同一张图重画抖动一致，不闪
    var themeDone = false;

    function registerTheme() {
        if (themeDone || !global.echarts) return;
        global.echarts.registerTheme('chalk', {
            color: COLORS,
            backgroundColor: 'transparent',
            fontFamily: FONT,
            textStyle: { fontFamily: FONT, color: INK },
            animationDuration: ANIM,
            animationDurationUpdate: Math.round(ANIM * 0.6),
            animationEasing: EASE,
            animationEasingUpdate: EASE,
            title: { textStyle: { color: INK, fontSize: 13, fontWeight: '600' } },
            tooltip: {
                backgroundColor: 'rgba(15,42,32,.94)', borderColor: FAINT,
                textStyle: { color: INK, fontSize: 12 }, confine: true
            }
        });
        themeDone = true;
    }

    // ---------------------------------------------------------------- 小工具
    function isNum(v) { return typeof v === 'number' && isFinite(v); }
    function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }
    function col(i) { return COLORS[((i | 0) % COLORS.length + COLORS.length) % COLORS.length]; }
    function vis(step, rv) { return !(step && rv < step); }
    function pad(n) { return (n < 10 ? '0' : '') + n; }

    // 数据坐标 → 等比像素：给 unitcircle / geometry 这类「看着必须像 90°」的图用
    function fitAspect(xr, yr, w, h) {
        var dx = Math.max(1e-6, xr[1] - xr[0]), dy = Math.max(1e-6, yr[1] - yr[0]);
        var cx = (xr[0] + xr[1]) / 2, cy = (yr[0] + yr[1]) / 2;
        var unit = Math.max(dx / Math.max(1, w), dy / Math.max(1, h)); // 每像素对应数据量
        var hw = unit * w / 2, hh = unit * h / 2;
        return { x: [cx - hw, cx + hw], y: [cy - hh, cy + hh] };
    }

    function axisCommon(extra) {
        var a = {
            axisLine: { lineStyle: { color: AXIS, width: 1.2 } },
            axisTick: { show: false },
            axisLabel: { color: SUB, fontSize: 10, hideOverlap: true },
            splitLine: { show: true, lineStyle: { color: GRID_LINE, type: [4, 5] } },
            minorTick: { show: false }
        };
        if (extra) { for (var k in extra) a[k] = extra[k]; }
        return a;
    }

    function hiddenAxis(extra) {
        var a = { axisLine: { show: false }, axisTick: { show: false },
                  axisLabel: { show: false }, splitLine: { show: false } };
        if (extra) { for (var k in extra) a[k] = extra[k]; }
        return a;
    }

    function gridBox(padL, padR, padT, padB) {
        return { left: padL, right: padR, top: padT, bottom: padB, containLabel: false };
    }

    // ---------------------------------------------------------------- 覆盖层（rough.js 手绘）
    function makeOverlay(w, h) {
        var c = document.createElement('canvas');
        c.className = 'tbc-rough';
        c.style.cssText = 'position:absolute;left:0;top:0;pointer-events:none;z-index:2';
        var dpr = Math.min(2.5, global.devicePixelRatio || 1);
        c.width = Math.max(1, Math.round(w * dpr));
        c.height = Math.max(1, Math.round(h * dpr));
        c.style.width = w + 'px';
        c.style.height = h + 'px';
        var ctx = c.getContext('2d');
        ctx.scale(dpr, dpr);
        var rc = global.rough ? global.rough.canvas(c) : null;
        return { canvas: c, ctx: ctx, rough: rc, w: w, h: h };
    }

    function chalkStroke(ov, color, width, fill, fillStyle) {
        // 实测本地 vendor rough：多边形/折线只吃 [x,y] 点集（传 {x,y} 会被静默画成空），
        // fillStyle 默认 hachure（斜线排刷 = 粉笔阴影），大面积流带用 solid 免糊成一团
        return {
            stroke: color || INK, strokeWidth: width || 2, seed: ROUGH_SEED,
            roughness: fill ? 1.4 : 1.1, bowing: 1.2,
            fill: fill || null, fillStyle: fill ? (fillStyle || 'hachure') : null,
            hachureGap: 4, hachureAngle: 48, fillWeight: 1.4
        };
    }

    // rough.js 命令名：line(x1,y1,x2,y2) / linearPath(pts) / polygon(pts) / ellipse / arc
    // pts 一律为 [[x,y],...]；点集格式错了不报错但什么都不画，务必保持数组对
    function ovLine(ov, p1, p2, color, width) {
        if (!ov.rough) { ov.ctx.strokeStyle = color || INK; ov.ctx.lineWidth = width || 2;
            ov.ctx.beginPath(); ov.ctx.moveTo(p1[0], p1[1]); ov.ctx.lineTo(p2[0], p2[1]); ov.ctx.stroke(); return; }
        ov.rough.line(p1[0], p1[1], p2[0], p2[1], chalkStroke(ov, color || INK, width || 2));
    }
    function ovPath(ov, pts, close, color, width, fill, fillStyle) {
        var arr = pts.map(function (p) { return [p[0], p[1]]; });
        if (close && arr.length) arr.push([arr[0][0], arr[0][1]]);
        if (!arr.length) return;
        if (!ov.rough) {
            var g = ov.ctx; g.strokeStyle = color || INK; g.lineWidth = width || 2;
            g.beginPath(); arr.forEach(function (p, i) { i ? g.lineTo(p[0], p[1]) : g.moveTo(p[0], p[1]); });
            if (close) g.closePath(); if (fill) { g.fillStyle = fill; g.fill(); } g.stroke(); return;
        }
        if (close) ov.rough.polygon(arr, chalkStroke(ov, color || INK, width || 2, fill, fillStyle));
        else ov.rough.linearPath(arr, chalkStroke(ov, color || INK, width || 2, null));
    }
    function ovEllipse(ov, cx, cy, rx, ry, color, width) {
        if (!ov.rough) { var g = ov.ctx; g.strokeStyle = color || INK; g.lineWidth = width || 2;
            g.beginPath(); g.ellipse(cx, cy, Math.abs(rx), Math.abs(ry), 0, 0, Math.PI * 2); g.stroke(); return; }
        // rough 的 ellipse 第二组参数是全宽/全高（内部再 /2），这里传的 rx/ry 是半径 → ×2
        ov.rough.ellipse(cx, cy, Math.abs(rx) * 2, Math.abs(ry) * 2, chalkStroke(ov, color || INK, width || 2));
    }
    function ovArc(ov, cx, cy, r, a0, sweep, color, width) {   // 弧度：数学向（逆时针、y 向上）
        var n = Math.max(8, Math.round(Math.abs(sweep) / 0.16)), pts = [];
        for (var i = 0; i <= n; i++) {
            var a = a0 + sweep * i / n;
            pts.push([cx + r * Math.cos(a), cy - r * Math.sin(a)]);
        }
        ovPath(ov, pts, false, color || INK, width || 1.8);
    }
    function ovArrow(ov, from, to, color, width) {
        ovLine(ov, from, to, color, width);
        var ang = Math.atan2(to[1] - from[1], to[0] - from[0]), L = 7;
        ovLine(ov, to, [to[0] - L * Math.cos(ang - 0.42), to[1] - L * Math.sin(ang - 0.42)], color, width);
        ovLine(ov, to, [to[0] - L * Math.cos(ang + 0.42), to[1] - L * Math.sin(ang + 0.42)], color, width);
    }
    function ovText(ov, x, y, s, opt) {
        s = String(s == null ? '' : s);
        if (!s) return;
        var g = ov.ctx, o = opt || {};
        g.save();
        g.fillStyle = o.color || SUB;
        g.font = (o.weight ? o.weight + ' ' : '') + (o.size || 11) + 'px ' + FONT;
        g.textAlign = o.align || 'center';
        g.textBaseline = o.baseline || 'middle';
        if (o.maxW) {                       // 超宽自动缩字号（保持粉笔一行可读）
            var wpx = g.measureText(s).width;
            if (wpx > o.maxW) {
                var sz = Math.max(8, Math.floor((o.size || 11) * o.maxW / wpx));
                g.font = (o.weight ? o.weight + ' ' : '') + sz + 'px ' + FONT;
            }
        }
        g.fillText(s, x, y);
        g.restore();
    }

    // ---------------------------------------------------------------- 各图型构建器
    // builder(ctx) 返回 {option, overlay?}；ctx = {d, rv, W, H, ov, px(pt), chart}
    // px(pt) 由 caller 在建好 chart 后注入：数据坐标 → 容器像素。

    function breakable(segs) {
        var out = [], first = true;
        segs.forEach(function (sg) {
            if (!sg || !sg.length) return;
            if (!first) out.push([null, null]);
            sg.forEach(function (p) { out.push([p[0], p[1]]); });
            first = false;
        });
        return out;
    }

    function buildFunction(C) {
        var d = C.d, rv = C.rv;
        var xr = d.x_range || [-1, 1], yr = d.y_range || [-1, 1];
        var series = [];
        (d.curves || []).forEach(function (cv, i) {
            series.push({
                type: 'line', name: cv.expr || ('\u5c55\u793a ' + (i + 1)), data: breakable(cv.segs || []),
                symbol: 'none', smooth: false, connectNulls: false, z: 5,
                lineStyle: { width: 2.4, color: col(i) },
                emphasis: { focus: 'series' },
                animationDuration: ANIM + i * 160, animationEasing: EASE
            });
        });
        var shades = (d.shades || []).filter(function (s) { return vis(s.step, rv); });
        return {
            grid: gridBox(38, 14, 14, 24),
            xAxis: axisCommon({ type: 'value', min: xr[0], max: xr[1], axisLine: { show: true, onZero: true, lineStyle: { color: AXIS, width: 1.2 } } }),
            yAxis: axisCommon({ type: 'value', min: yr[0], max: yr[1], axisLine: { show: true, onZero: true, lineStyle: { color: AXIS, width: 1.2 } } }),
            series: series, _shades: shades,
            _guides: (d.guides || []).filter(function (g) { return vis(g.step, rv); }),
            _tangents: (d.tangents || []).filter(function (t) { return vis(t.step, rv); }),
            _marks: (d.marks || []).filter(function (m) { return vis(m.step, rv); })
        };
    }

    // 阴影 / 辅助线 / 切线 / 标记点：ECharts graphic（随 chart 重绘，像素级换算走 convertToPixel）
    function functionGraphics(sub, C) {
        var els = [];
        (sub._shades || []).forEach(function (s, i) {
            var pts = [];
            (s.upper || []).forEach(function (p) { pts.push(C.px(p)); });
            (s.lower || []).slice().reverse().forEach(function (p) { pts.push(C.px(p)); });
            if (pts.length > 2) {
                els.push({ type: 'polygon', shape: { points: pts },
                           style: { fill: col(i) + '33', stroke: col(i) + '88', lineWidth: 1 },
                           silent: true, z2: 1 });
                if (s.label) {
                    var mid = pts[Math.floor(pts.length / 4)];
                    els.push({ type: 'text', x: mid[0], y: mid[1], style: { text: s.label, fill: INK,
                           font: '11px ' + FONT, textAlign: 'center' }, silent: true });
                }
            }
        });
        (sub._guides || []).forEach(function (g) {
            var a = C.px([g.x1, g.y1]), b = C.px([g.x2, g.y2]);
            els.push({ type: 'line', shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] },
                       style: { stroke: FAINT, lineWidth: 1.2, lineDash: [5, 4] }, silent: true, z2: 2 });
            if (g.label) els.push({ type: 'text', x: (a[0] + b[0]) / 2 + 4, y: (a[1] + b[1]) / 2 - 6,
                       style: { text: g.label, fill: SUB, font: '11px ' + FONT } , silent: true });
        });
        (sub._tangents || []).forEach(function (t) {
            var a = C.px([t.seg[0][0], t.seg[0][1]]), b = C.px([t.seg[1][0], t.seg[1][1]]);
            els.push({ type: 'line', shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] },
                       style: { stroke: '#f87171', lineWidth: 2 }, silent: true, z2: 3 });
            if (t.label) els.push({ type: 'text', x: b[0] + 4, y: b[1] - 6,
                       style: { text: t.label + (isNum(t.k) ? '  k=' + (+t.k).toFixed(2) : ''),
                                fill: '#f87171', font: '11px ' + FONT }, silent: true });
        });
        (sub._marks || []).forEach(function (m, i) {
            if (!isNum(m.x) || !isNum(m.y)) return;
            var p = C.px(m);
            els.push({ type: 'circle', shape: { cx: p[0], cy: p[1], r: 4 },
                       style: { fill: INK, stroke: BG, lineWidth: 1.5 }, silent: true, z2: 4 });
            els.push({ type: 'text', x: p[0] + 7, y: p[1] - 7,
                       style: { text: m.name || ('M' + (i + 1)), fill: INK, font: '11px ' + FONT }, silent: true });
        });
        return els;
    }

    var NL_AXIS = 0.28;     // 数轴基线（数据坐标，y 轴 0~1）
    var NL_ROW0 = 0.50;     // 区间第一行
    var NL_ROW = 0.16;      // 区间行距

    function buildNumberline(C) {
        var d = C.d, rv = C.rv;
        var rng = d.range || [-5, 5];
        var pts = (d.points || []).filter(function (p) { return vis(p.step, rv); });
        var ivs = (d.intervals || []).filter(function (i) { return vis(i.step, rv); });
        // 计划口径：numberline = custom（区间线段）+ scatter（标注点）
        var series = [];
        if (ivs.length) {
            series.push({
                type: 'custom', name: '\u533a\u95f4', z: 6,
                data: ivs.map(function (iv, i) { return { value: [iv.from, iv.to], lab: iv.label, ci: i, hi: i % 2 }; }),
                renderItem: function (params, api) {
                    // custom 系列取值必须按维度调 api.value(i)：直接拿 api.value 得到的是函数；
                    // 标签走闭包里的 ivs（params.data 在不同版本形态不一致，不依赖它）
                    var v0 = api.value(0), v1 = api.value(1);
                    if (!isNum(v0) || !isNum(v1)) return null;
                    var rowY = NL_ROW0 + (params.dataIndex % 2) * NL_ROW;
                    var A = api.coord([v0, rowY]);
                    var B = api.coord([v1, rowY]);
                    var c = col(params.dataIndex);
                    var lab = (ivs[params.dataIndex] || {}).label || '';
                    var kids = [
                        { type: 'line', shape: { x1: A[0], y1: A[1], x2: B[0], y2: B[1] }, style: { stroke: c, lineWidth: 3 } },
                        { type: 'circle', shape: { cx: A[0], cy: A[1], r: 4 }, style: { fill: 'none', stroke: c, lineWidth: 2 } },
                        { type: 'circle', shape: { cx: B[0], cy: B[1], r: 4 }, style: { fill: 'none', stroke: c, lineWidth: 2 } }
                    ];
                    if (lab) {
                        kids.push({ type: 'text', style: { text: lab, fill: c, font: 'bold 11.5px ' + FONT,
                                    x: (A[0] + B[0]) / 2, y: A[1] - 17, textAlign: 'center' } });
                    }
                    return { type: 'group', children: kids };
                },
                animationDuration: ANIM
            });
        }
        if (pts.length) {
            series.push({
                type: 'scatter', name: '\u6807\u6ce8\u70b9', z: 8,
                data: pts.map(function (p) { return { name: p.label || fmtTick(p.v), value: [p.v, NL_AXIS] }; }),
                symbolSize: 12, itemStyle: { color: INK, borderColor: BG, borderWidth: 2 },
                label: { show: true, position: 'top', distance: 11, color: INK, fontSize: 11.5,
                         fontWeight: 'bold', formatter: '{b}' },
                animationDuration: ANIM + 120
            });
        }
        return {
            grid: gridBox(12, 12, 10, 10),
            xAxis: { type: 'value', min: rng[0], max: rng[1], position: 'bottom',
                     axisLine: { show: false }, axisTick: { show: false },
                     axisLabel: { show: false }, splitLine: { show: false } },
            yAxis: hiddenAxis({ type: 'value', min: 0, max: 1 }),
            series: series, _pts: pts, _ivs: ivs, _range: rng
        };
    }
    function overlayNumberline(sub, C) {
        var ov = C.ov, y = C.px([0, NL_AXIS])[1];
        var e0 = C.px([sub._range[0], 0])[0], e1 = C.px([sub._range[1], 0])[0];
        ovArrow(ov, [e0, y], [e1, y], INK, 2);
        var step = niceStep(sub._range[1] - sub._range[0]);
        for (var v = Math.ceil(sub._range[0] / step) * step; v <= sub._range[1] + 1e-9; v += step) {
            var x = C.px([v, 0])[0];
            ovLine(ov, [x, y - 4], [x, y + 4], FAINT, 1.4);
            if (!isNum(v) || Math.abs(v) > 1e-9) ovText(ov, x, y + 26, fmtTick(v), { color: SUB, size: 10 });
        }
    }

    function fmtTick(v) {
        if (!isNum(v)) return '';
        var a = Math.abs(v);
        if (a >= 1000) return String(Math.round(v));
        if (Math.abs(v - Math.round(v)) < 1e-9) return String(Math.round(v));
        return String(Math.round(v * 100) / 100);
    }
    function niceStep(span) {
        var raw = span / 8, mag = Math.pow(10, Math.floor(Math.log(Math.max(1e-9, raw)) / Math.LN10));
        var n = raw / mag;
        return (n < 1.5 ? 1 : n < 3 ? 2 : n < 7 ? 5 : 10) * mag;
    }

    function buildGeometry(C) {
        var d = C.d, rv = C.rv;
        var v = d.view || { xmin: -1, xmax: 1, ymin: -1, ymax: 1 };
        var fit = fitAspect([v.xmin, v.xmax], [v.ymin, v.ymax], C.W - 24, C.H - 24);
        return {
            grid: gridBox(12, 12, 12, 12),
            xAxis: hiddenAxis({ type: 'value', min: fit.x[0], max: fit.x[1] }),
            yAxis: hiddenAxis({ type: 'value', min: fit.y[0], max: fit.y[1] }),
            series: [],
            _points: (d.points || []).filter(function (p) { return vis(p.step, rv); }),
            _segments: (d.segments || []).filter(function (s) { return vis(s.step, rv); }),
            _circles: (d.circles || []).filter(function (c) { return vis(c.step, rv); }),
            _polygons: (d.polygons || []).filter(function (p) { return vis(p.step, rv); }),
            _angles: (d.angles || []).filter(function (a) { return vis(a.step, rv); }),
            _ticks: (d.ticks || []).filter(function (t) { return vis(t.step, rv); }),
            _dims: (d.dims || []).filter(function (x) { return vis(x.step, rv); }),
            _notes: (d.notes || []).filter(function (n) { return vis(n.step, rv); }),
            _named: {}
        };
    }
    function overlayGeometry(sub, C) {
        var ov = C.ov, byName = {};
        function P(x, y) { return C.px([x, y]); }
        (sub._points || []).forEach(function (p) {
            byName[p.label] = [p.x, p.y];
            var q = P(p.x, p.y);
            ovEllipse(ov, q[0], q[1], 3, 3, INK, 1.6);
            ovText(ov, q[0] + 9, q[1] - 8, p.label, { color: INK, size: 12, weight: 'bold' });
        });
        function ref(lab) { var n = byName[lab]; return n ? P(n[0], n[1]) : null; }
        (sub._segments || []).forEach(function (s, i) {
            var a = ref(s.a), b = ref(s.b);
            if (a && b) ovLine(ov, a, b, col(i), 2.2);
        });
        (sub._circles || []).forEach(function (c, i) {
            var q = P(c.cx, c.cy), e = P(c.cx + c.r, c.cy);
            var rx = Math.abs(e[0] - q[0]), ry = Math.abs(e[1] - q[1]);
            // 等比后 rx≈ry；取两者均值更稳
            var r = (rx + ry) / 2;
            ovEllipse(ov, q[0], q[1], r, r, col(i + 1), 2);
            if (c.label) ovText(ov, q[0], q[1] - r - 10, c.label, { color: SUB, size: 11 });
        });
        (sub._polygons || []).forEach(function (pg, i) {
            var pts = (pg.pts || []).map(function (p) { return P(p.x, p.y); });
            if (pts.length > 2) {
                ovPath(ov, pts, true, col(i), 2.2, pg.fill ? col(i) + '2a' : null);
                if (pg.label) {
                    var cx = pts.reduce(function (s, p) { return s + p[0]; }, 0) / pts.length;
                    var cy = pts.reduce(function (s, p) { return s + p[1]; }, 0) / pts.length;
                    ovText(ov, cx, cy, pg.label, { color: INK, size: 11, weight: 'bold' });
                }
            }
        });
        (sub._angles || []).forEach(function (a) {
            var q = P(a.vx, a.vy);
            if (a.square) {
                var s = 9, ux = Math.cos(a.a0), uy = -Math.sin(a.a0);
                var vx = Math.cos(a.a0 + a.sweep), vy = -Math.sin(a.a0 + a.sweep);
                ovLine(ov, [q[0] + ux * s, q[1] + uy * s], [q[0] + ux * s + vx * s, q[1] + uy * s + vy * s], INK, 1.6);
                ovLine(ov, [q[0] + vx * s, q[1] + vy * s], [q[0] + vx * s + ux * s, q[1] + vy * s + uy * s], INK, 1.6);
            } else {
                ovArc(ov, q[0], q[1], Math.min(26, Math.max(12, a.r * 22)), a.a0, a.sweep, '#fcd34d', 1.8);
            }
            if (a.label) { var l = P(a.lx, a.ly); ovText(ov, l[0], l[1], a.label, { color: '#fcd34d', size: 11 }); }
        });
        (sub._ticks || []).forEach(function (t) {
            (t.items || []).forEach(function (it) {
                (it.lines || []).forEach(function (ln) {
                    ovLine(ov, P(ln[0][0], ln[0][1]), P(ln[1][0], ln[1][1]), INK, 1.8);
                });
            });
        });
        (sub._dims || []).forEach(function (dm) {
            var a = P(dm.x1, dm.y1), b = P(dm.x2, dm.y2);
            ovArrow(ov, a, b, SUB, 1.5);
            ovArrow(ov, b, a, SUB, 1.5);
            ovLine(ov, P(dm.ext1[0][0], dm.ext1[0][1]), P(dm.ext1[1][0], dm.ext1[1][1]), FAINT, 1);
            ovLine(ov, P(dm.ext2[0][0], dm.ext2[0][1]), P(dm.ext2[1][0], dm.ext2[1][1]), FAINT, 1);
            ovText(ov, P(dm.lx, dm.ly)[0], P(dm.lx, dm.ly)[1] - 2, dm.label, { color: SUB, size: 11 });
        });
        (sub._notes || []).forEach(function (n) {
            ovText(ov, P(n.x, n.y)[0], P(n.x, n.y)[1], n.text, { color: '#fcd34d', size: 11.5, align: 'left' });
        });
    }

    function buildStats(C) {
        var d = C.d, rv = C.rv, shape = d.shape;
        if (shape === 'pie') {
            var slices = (d.slices || []).filter(function (s) { return vis(s.step, rv); });
            return {
                series: [{
                    type: 'pie', radius: ['0%', '68%'], center: ['50%', '52%'],
                    data: slices.map(function (s, i) { return { name: s.label, value: s.value, itemStyle: { color: s.color || col(i) } }; }),
                    label: { color: INK, fontSize: 11, formatter: '{b}\n{d}%' },
                    labelLine: { lineStyle: { color: FAINT } },
                    itemStyle: { borderColor: BG, borderWidth: 2 },
                    animationType: 'expansion', animationDuration: ANIM + 200, animationEasing: EASE
                }],
                _slices: slices
            };
        }
        if (shape === 'box') {
            var boxes = (d.boxes || []).filter(function (b) { return vis(b.step, rv); });
            var ys = [];
            boxes.forEach(function (b) { ys.push(b.min, b.max); });
            var yr = d.y_range || (ys.length ? [Math.min.apply(null, ys), Math.max.apply(null, ys)] : [0, 1]);
            return {
                grid: gridBox(44, 14, 14, 26),
                xAxis: axisCommon({ type: 'category', data: (d.categories || boxes.map(function (b) { return b.name; })),
                                   boundaryGap: true, splitLine: { show: false } }),
                yAxis: axisCommon({ type: 'value', min: yr[0], max: yr[1] }),
                series: [], _boxes: boxes
            };
        }
        var cats = d.categories || [];
        var seriesIn = d.series || [];
        var isHist = shape === 'histogram';
        var series = seriesIn.map(function (s, i) {
            return {
                type: isHist ? 'bar' : (shape === 'line' ? 'line' : 'bar'),
                name: s.name || ('\u7cfb\u5217' + (i + 1)),
                data: (s.values || []).map(function (v, k) {
                    // 八期方案 A：后端契约总带 series 色（老师可指定），照契约上色；
                    // 旧归档契约无 color 时退回按类别轮色，观感不变
                    var cc = s.color || col(k + i);
                    return { value: v, itemStyle: { color: isHist ? FAINT : cc, borderColor: isHist ? FAINT : cc, borderWidth: isHist ? 1.6 : 0 } };
                }),
                barWidth: isHist ? '96%' : undefined,
                barCategoryGap: isHist ? '2%' : '22%',
                itemStyle: { borderRadius: isHist ? 0 : [3, 3, 0, 0] },
                label: { show: !isHist, position: 'top', color: SUB, fontSize: 10 },
                animationDelay: function (idx) { return idx * 90; },
                animationDuration: ANIM, animationEasing: EASE
            };
        });
        if (shape === 'scatter') {
            var pts = (d.series || []);
            var allX = [], allY = [];
            series = pts.map(function (s, i) {
                var data = (s.points || []).filter(function (p) { return vis(p.step, rv); }).map(function (p) {
                    allX.push(p.x); allY.push(p.y);
                    return { value: [p.x, p.y], name: p.label || '' };
                });
                return {
                    type: 'scatter', name: s.name || ('\u7cfb\u5217' + (i + 1)), data: data,
                    symbolSize: 9, itemStyle: { color: s.color || col(i) },
                    // v0.2.7 系列指认：highlight 整组时放大该组、自动 blur 其余
                    emphasis: { focus: 'series', scale: 1.7,
                                blurScope: 'coordinateSystem' },
                    label: { show: true, position: 'right', formatter: '{b}', color: SUB, fontSize: 10 },
                    animationDuration: ANIM, animationDelay: function (idx) { return idx * 40; }
                };
            });
            var t = d.trend;
            if (t && rv >= 1) {
                allX.push(t.seg[0][0], t.seg[1][0]);
                allY.push(t.seg[0][1], t.seg[1][1]);
                series.push({
                    type: 'line', name: t.equation || '\u56de\u5f52\u7ebf', silent: true,
                    data: [[t.seg[0][0], t.seg[0][1]], [t.seg[1][0], t.seg[1][1]]],
                    symbol: 'none', lineStyle: { color: '#fcd34d', width: 2.2, type: [7, 5] },
                    animationDuration: ANIM + 300
                });
            }
            var xr2 = d.x_range || (allX.length ? [Math.min.apply(null, allX), Math.max.apply(null, allX)] : [0, 1]);
            var yr2 = d.y_range || (allY.length ? [Math.min.apply(null, allY), Math.max.apply(null, allY)] : [0, 1]);
            return {
                grid: gridBox(46, 16, 16, 28),
                xAxis: axisCommon({ type: 'value', min: xr2[0], max: xr2[1],
                                   axisLine: { show: true, onZero: false, lineStyle: { color: AXIS } } }),
                yAxis: axisCommon({ type: 'value', min: yr2[0], max: yr2[1],
                                   axisLine: { show: true, onZero: false, lineStyle: { color: AXIS } } }),
                // v0.2.7 图例常显：多系列散点必须把「颜色↔系列名」画上板
                //（监督/无监督事故：两色点没图例，学生不知道黄蓝各是什么）
                legend: series.length > 1
                    ? { top: 0, right: 4, textStyle: { color: SUB, fontSize: 10 },
                        itemWidth: 10, itemHeight: 8 } : undefined,
                series: series, _marks: (d.marks || []).filter(function (m) { return vis(m.step, rv); })
            };
        }
        var yr3 = d.y_range || [0, 1];
        return {
            grid: gridBox(44, 14, 18, 30),
            xAxis: axisCommon({ type: 'category', data: cats, boundaryGap: shape !== 'line',
                                splitLine: { show: false },
                                axisLabel: { color: SUB, fontSize: 10, interval: 0, rotate: cats.length > 6 ? 20 : 0 } }),
            yAxis: axisCommon({ type: 'value', min: yr3[0], max: yr3[1] }),
            legend: cats.length && seriesIn.length > 1
                ? { top: 0, right: 4, textStyle: { color: SUB, fontSize: 10 }, itemWidth: 10, itemHeight: 8 } : undefined,
            series: series
        };
    }
    // 箱线图：五数概括由 ECharts graphic 画（粉笔方框 + 须），坐标全走 convertToPixel
    function boxEls(C, b, i, n) {
        var p0 = C.px([i, 0]);
        var slot = n > 1 ? Math.abs(C.px([1, 0])[0] - p0[0]) : C.W * 0.4;
        var bw = clamp(slot * 0.46, 14, 52);
        var cx = p0[0];
        var y = function (v) { return C.px([0, v])[1]; };
        var c = col(i), els = [];
        els.push({ type: 'line', shape: { x1: cx, y1: y(b.min), x2: cx, y2: y(b.q1) }, style: { stroke: c, lineWidth: 1.8 }, silent: true });
        els.push({ type: 'line', shape: { x1: cx, y1: y(b.q3), x2: cx, y2: y(b.max) }, style: { stroke: c, lineWidth: 1.8 }, silent: true });
        [[b.min], [b.max]].forEach(function (e) {
            els.push({ type: 'line', shape: { x1: cx - bw * 0.35, y1: y(e[0]), x2: cx + bw * 0.35, y2: y(e[0]) }, style: { stroke: c, lineWidth: 1.8 }, silent: true });
        });
        els.push({ type: 'rect', shape: { x: cx - bw / 2, y: y(b.q3), width: bw, height: Math.max(2, y(b.q1) - y(b.q3)) },
                   style: { fill: c + '2e', stroke: c, lineWidth: 2 }, silent: true });
        els.push({ type: 'line', shape: { x1: cx - bw / 2, y1: y(b.med), x2: cx + bw / 2, y2: y(b.med) },
                   style: { stroke: INK, lineWidth: 2.4 }, silent: true });
        els.push({ type: 'text', x: cx, y: y(b.max) - 12, style: { text: b.name + ' n=' + b.n, fill: SUB, font: '10px ' + FONT, textAlign: 'center' }, silent: true });
        return els;
    }


    function buildDiagram(C) {
        var d = C.d, rv = C.rv, shape = d.shape;
        if (shape === 'tree') {
            var root = pruneTree(d.root, rv, 0);
            return {
                series: [{
                    type: 'tree', data: [root], left: '4%', right: '16%', top: '6%', bottom: '6%',
                    orient: 'LR', symbol: 'circle', symbolSize: 9, initialTreeDepth: -1,
                    lineStyle: { color: FAINT, width: 1.6 },
                    itemStyle: { color: INK, borderColor: BG, borderWidth: 1.5 },
                    label: { color: INK, fontSize: 12, fontFamily: FONT, position: 'right', verticalAlign: 'middle', align: 'left' },
                    leaves: { label: { position: 'right' } },
                    expandAndCollapse: false, animationDuration: ANIM + 150, animationEasing: EASE
                }]
            };
        }
        // 反向 y 轴（屏幕坐标：y 越大越靠下）必须用 inverse，min>max 写法 ECharts 不认
        if (shape === 'sankey') {
            // 本地 vendor 的 ECharts 6.1.0 不含 sankey 布局（节点值全 null），
            // 分层排版在本引擎自己做，手绘层画流带（契约不变：只吃 nodes/links）
            return {
                grid: gridBox(8, 8, 8, 8),
                xAxis: hiddenAxis({ type: 'value', min: 0, max: 100 }),
                yAxis: hiddenAxis({ type: 'value', min: 0, max: 100, inverse: true }),
                series: [], _sk: sankeyLayout(d)
            };
        }
        if (shape === 'funnel') {
            return {
                color: COLORS,
                series: [{
                    type: 'funnel', left: '8%', right: '8%', top: 14, bottom: 14,
                    sort: 'none', gap: 4, minSize: '12%',
                    data: (d.slices || []).filter(function (s) { return vis(s.step, rv); })
                        .map(function (s, i) { return { name: s.label, value: s.value, itemStyle: { color: col(i) } }; }),
                    label: { color: INK, fontSize: 12, fontFamily: FONT, formatter: '{b}  {c}' },
                    labelLine: { show: false },
                    itemStyle: { borderColor: BG, borderWidth: 2, opacity: 0.92 },
                    animationDuration: ANIM + 150
                }]
            };
        }
        if (shape === 'barmodel') {
            return {
                grid: gridBox(10, 10, 10, 10),
                xAxis: hiddenAxis({ type: 'value', min: 0, max: 100 }),
                yAxis: hiddenAxis({ type: 'value', min: 0, max: 100 }),
                series: [], _parts: (d.parts || []).filter(function (p) { return vis(p.step, rv); }),
                _total: d.total || ''
            };
        }
        // flow：360x240 像素契约 → 铺满坐标（y 向下为正，故 inverse）
        return {
            grid: gridBox(6, 6, 6, 6),
            xAxis: hiddenAxis({ type: 'value', min: 0, max: 360 }),
            yAxis: hiddenAxis({ type: 'value', min: 0, max: 240, inverse: true }),
            series: [], _nodes: (d.nodes || []).filter(function (n) { return vis(n.step, rv); }),
            _edges: (d.edges || []).filter(function (e) { return vis(e.step, rv); })
        };
    }
    // sankey 分层排版：输出归一化坐标（x/y 都在 0~100，y 轴 inverse → 数值越大越靠下）
    function sankeyLayout(d) {
        var names = (d.nodes || []).map(function (n) { return n.name; });
        var idx = {};
        names.forEach(function (nm, i) { idx[nm] = i; });
        var links = (d.links || []).filter(function (l) {
            return idx[l.from] != null && idx[l.to] != null;
        });
        if (!names.length || !links.length) return null;
        var ins = names.map(function () { return 0; });
        var outs = names.map(function () { return 0; });
        links.forEach(function (l) { outs[idx[l.from]] += l.value; ins[idx[l.to]] += l.value; });
        var val = names.map(function (nm, i) { return Math.max(ins[i], outs[i]) || 1; });
        // 深度：最长路径（环只限制迭代次数，不致挂死）
        var depth = names.map(function (nm, i) { return ins[i] > 0 ? 0 : 0; });
        var guard = 0, changed = true;
        while (changed && guard++ < names.length * 4 + 8) {
            changed = false;
            links.forEach(function (l) {
                var a = idx[l.from], b = idx[l.to];
                if (depth[b] < depth[a] + 1) { depth[b] = depth[a] + 1; changed = true; }
            });
        }
        var cols = [];
        names.forEach(function (nm, i) {
            var c = depth[i];
            (cols[c] = cols[c] || []).push(i);
        });
        var nCol = cols.length, NW = 9, X0 = 3, X1 = 97, Y0 = 4, Y1 = 96;
        var span = nCol > 1 ? (X1 - X0 - NW) / (nCol - 1) : 0;
        var nodes = [];
        cols.forEach(function (list, ci) {
            if (!list) return;
            var tot = list.reduce(function (s, i) { return s + val[i]; }, 0);
            var gapN = Math.max(1, list.length - 1);
            var usable = (Y1 - Y0) - gapN * 3;
            var unit = usable / Math.max(1e-6, tot);
            var y = Y0;
            list.forEach(function (i) {
                var h = Math.max(1.6, val[i] * unit);
                nodes[i] = { name: names[i], value: val[i],
                             x: X0 + ci * span, y: y, h: h, w: NW,
                             outAt: 0, inAt: 0 };
                y += h + 3;
            });
        });
        // 流带：按进出顺序分配子区间（node 局部游标）
        var bands = [];
        links.forEach(function (l) {
            var a = nodes[idx[l.from]], b = nodes[idx[l.to]];
            if (!a || !b) return;
            var ua = a.h / Math.max(1e-6, Math.max(a.value, 1)) * l.value;
            var ub = b.h / Math.max(1e-6, Math.max(b.value, 1)) * l.value;
            bands.push({ from: a.name, to: b.name, value: l.value,
                         x0: a.x + a.w, y0: a.y + a.outAt, h0: ua,
                         x1: b.x, y1: b.y + b.inAt, h1: ub });
            a.outAt += ua; b.inAt += ub;
        });
        return { nodes: nodes, bands: bands };
    }

    function overlaySankey(sub, C) {
        var ov = C.ov, sk = sub._sk;
        if (!sk) return;
        (sk.bands || []).forEach(function (bd, i) {
            var c = col(i);
            var xa = bd.x0, xb = bd.x1;
            var top = [], bot = [];
            var t0 = bd.y0, t1 = bd.y0 + bd.h0, b0 = bd.y1, b1 = bd.y1 + bd.h1;
            for (var k = 0; k <= 10; k++) {
                var t = k / 10, e = t * t * (3 - 2 * t);        // smoothstep
                top.push([xa + (xb - xa) * t, t0 + (b0 - t0) * e]);
                bot.push([xa + (xb - xa) * t, t1 + (b1 - t1) * e]);
            }
            var pts = top.concat(bot.reverse());
            ovPath(ov, pts.map(function (p) { return C.px(p); }), true, c + '55', 1, c + '2e', 'solid');
        });
        (sk.nodes || []).forEach(function (n, i) {
            var p = C.px([n.x, n.y]), q = C.px([n.x + n.w, n.y + n.h]);
            var c = col(i);
            ovPath(ov, [[p[0], p[1]], [q[0], p[1]], [q[0], q[1]], [p[0], q[1]]], true, c, 1.8, c + '55');
            var lx = n.x > 50 ? p[0] - 4 : q[0] + 4;
            ovText(ov, lx, (p[1] + q[1]) / 2, n.name + ' ' + fmtTick(n.value),
                   { color: INK, size: 10.5, align: n.x > 50 ? 'right' : 'left' });
            C.markPx[n.name] = [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2];
        });
    }

    function pruneTree(node, rv, depth) {
        if (!node) return null;
        var keep = { name: node.name };
        var kids = (node.children || []).filter(function (c) { return depth + 1 <= rv; });
        if (kids.length) keep.children = kids.map(function (c) { return pruneTree(c, rv, depth + 1); });
        return keep;
    }
    function overlayDiagram(sub, C) {
        var ov = C.ov, d = C.d;
        if (d.shape === 'sankey') { overlaySankey(sub, C); return; }
        if (d.shape === 'barmodel') {
            var yT = C.px([0, 62])[1], yB = C.px([0, 38])[1];
            (sub._parts || []).forEach(function (p, i) {
                var x0 = C.px([p.x0, 0])[0], x1 = C.px([p.x1, 0])[0], c = col(i);
                ovPath(ov, [[x0, yT], [x1, yT], [x1, yB], [x0, yB]], true, c, 2.2, c + '33');
                ovText(ov, (x0 + x1) / 2, (yT + yB) / 2, p.label, { color: INK, size: 12, weight: 'bold', maxW: x1 - x0 - 6 });
                ovText(ov, (x0 + x1) / 2, yB + 14, p.label || '', { color: c, size: 10, maxW: x1 - x0 + 30 });
                ovLine(ov, [x0, yB + 4], [x0, yB + 8], FAINT, 1);
                ovLine(ov, [x1, yB + 4], [x1, yB + 8], FAINT, 1);
            });
            if (sub._total) {
                var a = C.px([4, 62])[1] - 12;
                ovText(ov, C.px([50, 0])[0], a, sub._total, { color: SUB, size: 11 });
            }
            return;
        }
        // flow
        (sub._edges || []).forEach(function (e) {
            var path = e.path || [];
            for (var i = 1; i < path.length; i++) {
                var p1 = C.px(path[i - 1]), p2 = C.px(path[i]);
                if (i === path.length - 1) ovArrow(ov, p1, p2, SUB, 1.8); else ovLine(ov, p1, p2, SUB, 1.8);
            }
            if (e.label) { var lp = C.px(e.labelPos || path[path.length - 1]); ovText(ov, lp[0] + 8, lp[1], e.label, { color: '#fcd34d', size: 10.5, align: 'left' }); }
        });
        (sub._nodes || []).forEach(function (n, i) {
            var p = C.px([n.x, n.y]), w = C.px([n.x + n.w, n.y])[0] - p[0], h = C.px([n.x, n.y + n.h])[1] - p[1];
            var c = col(i), cx = p[0] + w / 2, cy = p[1] + h / 2;
            if (n.shape === 'diamond') ovPath(ov, [[cx, p[1]], [p[0] + w, cy], [cx, p[1] + h], [p[0], cy]], true, c, 2, c + '26');
            else if (n.shape === 'ellipse') ovEllipse(ov, cx, cy, w / 2, h / 2, c, 2);
            else ovPath(ov, [[p[0], p[1]], [p[0] + w, p[1]], [p[0] + w, p[1] + h], [p[0], p[1] + h]], true, c, 2, c + '26');
            ovText(ov, cx, cy, n.text, { color: INK, size: 12, weight: 'bold', maxW: w - 6 });
        });
    }

    function buildPolar(C) {
        var d = C.d, rv = C.rv;
        var tr = d.theta_range || [0, 360];
        var curves = (d.curves || []).filter(function (c) { return vis(c.step, rv); });
        var rmax = 1;
        curves.forEach(function (cv) {
            (cv.segs || []).forEach(function (sg) {
                sg.forEach(function (p) { if (isNum(p[0]) && Math.abs(p[0]) > rmax) rmax = Math.abs(p[0]); });
            });
        });
        return {
            polar: { center: ['50%', '52%'], radius: '72%' },
            angleAxis: { type: 'value', min: tr[0], max: tr[1], startAngle: 0,
                         axisLine: { lineStyle: { color: AXIS } }, axisTick: { show: false },
                         axisLabel: { color: SUB, fontSize: 10, formatter: function (v) { return v + '\u00b0'; } },
                         splitLine: { lineStyle: { color: GRID_LINE } } },
            radiusAxis: { min: -Math.ceil(rmax * 1.08), max: Math.ceil(rmax * 1.08),
                          axisLine: { lineStyle: { color: AXIS } }, axisTick: { show: false },
                          axisLabel: { color: FAINT, fontSize: 9 },
                          splitLine: { lineStyle: { color: GRID_LINE } } },
            series: curves.map(function (cv, i) {
                return {
                    type: 'line', coordinateSystem: 'polar', name: cv.name || ('\u66f2\u7ebf' + (i + 1)),
                    data: breakable(cv.segs || []), symbol: 'none', smooth: false,
                    lineStyle: { width: 2.4, color: col(i) },
                    animationDuration: ANIM + i * 200
                };
            })
        };
    }

    function buildUnitcircle(C) {
        var d = C.d, rv = C.rv;
        var rays = (d.rays || []).filter(function (r) { return vis(r.step, rv); });
        var fit = fitAspect([-1.35, 1.35], [-1.2, 1.2], C.W - 30, C.H - 30);
        return {
            grid: gridBox(14, 14, 14, 14),
            xAxis: hiddenAxis({ type: 'value', min: fit.x[0], max: fit.x[1] }),
            yAxis: hiddenAxis({ type: 'value', min: fit.y[0], max: fit.y[1] }),
            series: [], _rays: rays, _show: d.show || []
        };
    }
    function overlayUnitcircle(sub, C) {
        var ov = C.ov;
        var o = C.px([0, 0]), e1 = C.px([1, 0]);
        var R = Math.abs(e1[0] - o[0]);
        // 圆 + 坐标轴
        ovEllipse(ov, o[0], o[1], R, R, FAINT, 1.6);
        ovArrow(ov, C.px([-1.3, 0]), C.px([1.3, 0]), AXIS, 1.4);
        ovArrow(ov, C.px([0, -1.15]), C.px([0, 1.15]), AXIS, 1.4);
        ovText(ov, o[0] + R + 8, o[1] + 10, 'x', { color: SUB, size: 11 });
        ovText(ov, o[0] + 10, o[1] - R - 6, 'y', { color: SUB, size: 11 });
        ovEllipse(ov, o[0] + R, o[1], 2.5, 2.5, INK, 1.4);
        ovText(ov, o[0] + R + 6, o[1] - 8, 'A(1,0)', { color: FAINT, size: 9.5, align: 'left' });
        var KINDC = { sin: '#f9a8d4', cos: '#7dd3fc', tan: '#fcd34d' };
        sub._rays.forEach(function (r, i) {
            var c = col(i), q = C.px([r.x, r.y]);
            ovLine(ov, o, q, c, 2.2);                                  // 终边
            (r.lines || []).forEach(function (ln) {
                var a = C.px(ln.from), b = C.px(ln.to);
                ovLine(ov, a, b, KINDC[ln.kind] || INK, 2.6);
                // 标签位置按线型错开：cos 躺在 x 轴上 → 往下提；sin/tan 是竖线 → 往右提
                var isCos = ln.kind === 'cos';
                ovText(ov, isCos ? (a[0] + b[0]) / 2 : b[0] + 7,
                       isCos ? a[1] + 15 : (a[1] + b[1]) / 2, ln.kind,
                       { color: KINDC[ln.kind] || INK, size: 10.5, weight: 'bold',
                         align: isCos ? 'center' : 'left' });
            });
            ovEllipse(ov, q[0], q[1], 3.4, 3.4, INK, 1.6);
            ovText(ov, q[0] + (r.x >= 0 ? 10 : -10), q[1] + (r.y >= 0 ? -10 : 12),
                   r.label, { color: c, size: 11.5, weight: 'bold', align: r.x >= 0 ? 'left' : 'right' });
            ovArc(ov, o[0], o[1], Math.max(16, R * 0.22), 0, Math.abs((r.deg % 360) * Math.PI / 180) * (r.deg < 0 ? -1 : 1), c, 1.6);
        });
    }

    function buildTimeline(C) {
        var d = C.d, rv = C.rv;
        var rng = d.range || [0, 1];
        var evs = (d.events || []).filter(function (e) { return vis(e.step, rv); });
        return {
            grid: gridBox(14, 14, 10, 10),
            xAxis: hiddenAxis({ type: 'value', min: rng[0], max: rng[1] }),
            yAxis: hiddenAxis({ type: 'value', min: -1, max: 1 }),
            series: [], _events: evs, _range: rng
        };
    }
    function overlayTimeline(sub, C) {
        var ov = C.ov, y = C.px([0, 0])[1];
        ovArrow(ov, [C.px([sub._range[0], 0])[0], y], [C.px([sub._range[1], 0])[0], y], INK, 2.2);
        // 同一侧的相邻事件错层（30 / 56 / 82），否则标题与注记叠字
        var stack = { up: 0, down: 0 };
        sub._events.forEach(function (e, i) {
            var x = C.px([e.t, 0])[0], sgn = e.side >= 0 ? -1 : 1, c = col(i);
            var key = sgn < 0 ? 'up' : 'down';
            var lev = stack[key] % 3; stack[key]++;
            var h = 30 + lev * 26;
            ovLine(ov, [x, y], [x, y + sgn * h], c, 2);
            ovEllipse(ov, x, y, 4, 4, c, 2);
            var by = sgn < 0 ? 'bottom' : 'top';
            var dir = sgn < 0 ? -1 : 1;                    // 向外（远离数轴）为正
            ovText(ov, x, y + sgn * h + dir * 4, e.label, { color: INK, size: 12, weight: 'bold', baseline: by });
            if (e.note) ovText(ov, x, y + sgn * h + dir * 19, e.note, { color: SUB, size: 10, baseline: by });
            ovText(ov, x, y - sgn * 12, fmtTick(e.t), { color: c, size: 10, baseline: sgn < 0 ? 'top' : 'bottom' });
        });
    }

    var BUILDERS = {
        function: buildFunction, numberline: buildNumberline, geometry: buildGeometry,
        stats: buildStats, diagram: buildDiagram, polar: buildPolar,
        unitcircle: buildUnitcircle, timeline: buildTimeline
    };
    var OVERLAYS = {
        numberline: overlayNumberline, geometry: overlayGeometry, diagram: overlayDiagram,
        unitcircle: overlayUnitcircle, timeline: overlayTimeline
    };
    // 该图型是否需要 rough 覆盖层
    function needsOverlay(type, shape) {
        if (type === 'numberline' || type === 'geometry' || type === 'unitcircle' || type === 'timeline') return true;
        if (type === 'diagram' && (shape === 'flow' || shape === 'barmodel' || shape === 'sankey')) return true;
        return false;
    }
    // 手绘主导：图形本体全在覆盖层，ECharts 只当坐标系（这类图关掉 ECharts 动画）
    function pureOverlay(type, shape) {
        if (type === 'geometry' || type === 'unitcircle' || type === 'timeline') return true;
        if (type === 'diagram' && (shape === 'flow' || shape === 'barmodel' || shape === 'sankey')) return true;
        return false;
    }
    var _rm = null;
    function reduceMotion() {
        if (_rm === null) {
            try { _rm = !!(global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches); }
            catch (e) { _rm = false; }
        }
        return _rm;
    }
    function overlayKey(type, shape) {
        if (type === 'diagram') return 'diagram';
        return type;
    }

    // ---------------------------------------------------------------- 实例
    function create(host, data, opts) {
        opts = opts || {};
        if (!global.echarts || !host) return null;
        registerTheme();
        var type = (data && data.plot_type) || '';
        var builder = BUILDERS[type];
        if (!builder) return null;

        var wrap = document.createElement('div');
        wrap.className = 'tbc-wrap';
        wrap.style.cssText = 'position:relative;width:100%;height:' + (opts.height || 300) + 'px;overflow:hidden';
        var ebox = document.createElement('div');
        ebox.className = 'tbc-echart';
        ebox.style.cssText = 'position:absolute;inset:0;z-index:1';
        wrap.appendChild(ebox);
        host.innerHTML = '';
        host.appendChild(wrap);

        var chart = global.echarts.init(ebox, 'chalk', { renderer: 'canvas' });
        var ov = null, sub = null, rv = (opts.reveal == null) ? Infinity : opts.reveal;
        var ovRaf = null, disposed = false;
        var markPx = {};                 // 手绘图型的可指认点：名字 → 容器像素
        var inst = null;
        var markList = (data.marks || []);

        function sizeNow() {
            return { W: wrap.clientWidth || 360, H: wrap.clientHeight || 260 };
        }

        function ctxBase(rvNow) {
            var s = sizeNow();
            return { d: data, rv: rvNow, W: s.W, H: s.H, chart: chart, ov: null,
                     sub: null,
                     px: function (p) {
                         var xy = Array.isArray(p) ? p : [p.x, p.y];
                         var q = chart.convertToPixel({ gridIndex: 0 }, [xy[0], xy[1]]);
                         return q || [0, 0];
                     } };
        }

        function pieGeom() {
            // 饼图没有直角坐标：用容器中心 + 半径还原 mark 的归一偏移
            var s = sizeNow();
            return { cx: s.W * 0.5, cy: s.H * 0.52, r: Math.min(s.W, s.H) * 0.68 / 2 };
        }

        function ensureOverlay() {
            var sz = sizeNow();
            if (ov && ov.w === sz.W && ov.h === sz.H) return ov;
            if (ov && ov.canvas.parentNode) ov.canvas.parentNode.removeChild(ov.canvas);
            ov = makeOverlay(sz.W, sz.H);
            wrap.appendChild(ov.canvas);
            return ov;
        }

        function overlayPaint(C, s, fn, prog) {
            var o = ensureOverlay(), g = o.ctx;
            g.save();
            g.clearRect(0, 0, o.w, o.h);
            if (prog < 1) {                    // 生长：粉笔从左往右扫
                g.beginPath();
                g.rect(0, 0, Math.max(2, o.w * prog), o.h);
                g.clip();
            }
            C.ov = o;
            C.markPx = markPx;
            C.px = function (p) {
                var xy = Array.isArray(p) ? p : [p.x, p.y];
                return chart.convertToPixel({ gridIndex: 0 }, [xy[0], xy[1]]) || [0, 0];
            };
            fn(s, C);
            g.restore();
        }

        function animateOverlay(C, s, fn) {
            if (ovRaf) { cancelAnimationFrame(ovRaf); ovRaf = null; }
            var t0 = Date.now();
            var tick = function () {
                var p = Math.min(1, (Date.now() - t0) / ANIM);
                overlayPaint(C, s, fn, p);
                ovRaf = p < 1 ? requestAnimationFrame(tick) : null;
            };
            tick();
        }

        function draw(rvNow, animate) {
            var C = ctxBase(rvNow);
            sub = builder(C);
            var option = {};
            for (var k in sub) if (k.charAt(0) !== '_') option[k] = sub[k];
            // 手绘主导的图型：ECharts 只留坐标系，视觉全在覆盖层（避免两套绘制打架）
            if (pureOverlay(type, data.shape) || reduceMotion()) {
                option.animation = false;
                option.backgroundColor = 'transparent';
            }
            chart.setOption(cleanOption(option), { notMerge: true });
            C.px = function (p) {
                var xy = Array.isArray(p) ? p : [p.x, p.y];
                return chart.convertToPixel({ gridIndex: 0 }, [xy[0], xy[1]]) || [0, 0];
            };
            var gfx = null;
            if (type === 'function') {
                gfx = functionGraphics(sub, C);
            } else if (type === 'stats' && data.shape === 'box') {
                var boxes = sub._boxes || [];
                gfx = boxes.map(function (b, i) {
                    return { type: 'group', id: 'tbc-box-' + i, children: boxEls(C, b, i, boxes.length) };
                });
            }
            if (gfx && gfx.length) {
                // replaceMerge：整批 graphic 重建，reveal 回退时不会残留旧元素
                chart.setOption({ graphic: gfx }, { notMerge: false, replaceMerge: ['graphic'] });
            }
            var fn = OVERLAYS[overlayKey(type, data.shape)];
            if (fn && needsOverlay(type, data.shape)) {
                if (animate && !reduceMotion()) animateOverlay(C, sub, fn);
                else overlayPaint(C, sub, fn, 1);
            } else if (ov) {
                ov.ctx.clearRect(0, 0, ov.w, ov.h);
            }
        }

        function cleanOption(o) {
            // 去掉构建期挂上去的私有字段 / undefined，避免 ECharts 报未知配置
            var out = {};
            for (var k in o) {
                if (k.charAt(0) === '_' || k === 'sub') continue;
                if (o[k] === undefined) continue;
                if (k === 'series') out[k] = (o[k] || []).map(cleanSeries);
                else out[k] = o[k];
            }
            if (!out.series) out.series = [];
            return out;
        }
        function cleanSeries(s) {
            var out = {};
            for (var k in s) {
                if (s[k] === undefined) continue;
                if (k === 'animationDelay' && typeof s[k] !== 'function') continue;
                out[k] = s[k];
            }
            return out;
        }

        draw(rv, !!opts.animate);

        inst = {
            type: type, data: data, element: wrap,
            get chart() { return chart; },
            reveal: function (n) {
                if (disposed) return;
                var next = (n == null) ? Infinity : n;
                if (next === rv) return;
                rv = next;
                draw(rv, true);
            },
            resize: function () {
                if (disposed) return;
                chart.resize();
                draw(rv, false);
            },
            // 激光笔落点：mark 序号（1 起）→ 客户端像素
            pointAt: function (mark) {
                var m = markList[mark - 1];
                if (!m) return null;
                var q;
                if (!isNum(m.x) || !isNum(m.y)) {
                    // 手绘图型（如自建 sankey 排版）：问覆盖层要刚记下的像素点
                    q = markPx[String(m.item || m.name)] || null;
                    if (!q) return null;
                } else if (type === 'stats' && data.shape === 'pie') {
                    var g = pieGeom();
                    q = [g.cx + m.x * g.r, g.cy - m.y * g.r];
                } else if (type === 'polar') {
                    q = chart.convertToPixel({ seriesIndex: 0 }, [isNum(m.r) ? m.r : 0, isNum(m.deg) ? m.deg : 0]);
                } else {
                    q = chart.convertToPixel({ gridIndex: 0 }, [m.x, m.y]);
                }
                if (!q) return null;
                var r = ebox.getBoundingClientRect();
                return { x: r.left + q[0], y: r.top + q[1] };
            },
            // 自动布局图型（树/桑基/漏斗/极坐标）的 mark 没有坐标：指认 = 高亮名字
            itemOf: function (mark) {
                var m = markList[mark - 1];
                if (!m) return null;
                if (isNum(m.x) && isNum(m.y)) return null;
                if (markPx[String(m.item || m.name)]) return null;   // 覆盖层已给像素点，走激光笔
                return m.item || m.name || null;
            },
            highlightItem: function (name) {
                if (!name) return false;
                try {
                    chart.dispatchAction({ type: 'highlight', name: String(name) });
                    chart.dispatchAction({ type: 'showTip', name: String(name) });
                    return true;
                } catch (e) { return false; }
            },
            // 系列级 mark（散点 marks 前几位带 series=N）：指整组用 highlightSeries，
            // 激光落点走 pointAt 的系列重心坐标，两者叠加＝学生看得到光标也看得到哪组亮
            seriesOf: function (mark) {
                var m = markList[mark - 1];
                return (m && isNum(m.series)) ? m.series : null;
            },
            highlightSeries: function (n) {
                if (disposed || !isNum(n)) return false;
                try {
                    chart.dispatchAction({ type: 'downplay', seriesIndex: 'all' });
                    chart.dispatchAction({ type: 'highlight', seriesIndex: n - 1 });
                    chart.dispatchAction({ type: 'showTip', seriesIndex: n - 1, dataIndex: 0 });
                    return true;
                } catch (e) { return false; }
            },
            clearHighlights: function () {
                try {
                    chart.dispatchAction({ type: 'downplay' });
                    chart.dispatchAction({ type: 'hideTip' });
                } catch (e) { /* ignore */ }
            },
            // 归档合成：图 + 标题 + 老师针对这张图说的话 → 一张 16:9 PNG
            toPNG: function (meta) {
                meta = meta || {};
                var TW = 1280, TH = 720;
                var out = document.createElement('canvas');
                out.width = TW; out.height = TH;
                var g = out.getContext('2d');
                var url = null;
                try { url = chart.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: BG }); } catch (e) { url = null; }
                var ocv = ov ? ov.canvas : null;
                return new Promise(function (resolve) {
                    var settled = false;
                    function compose(im) {
                        if (settled) return;
                        settled = true;
                        g.fillStyle = BG; g.fillRect(0, 0, TW, TH);
                        g.strokeStyle = 'rgba(243,239,226,.16)'; g.lineWidth = 2;
                        g.strokeRect(18, 18, TW - 36, TH - 36);
                        var capLines = wrapText(g, meta.caption || '', TW - 140, 21);
                        var capH = capLines.length * 30;
                        var boxW = TW - 80, boxH = TH - 96 - capH - 54;
                        if (im) {
                            var k = Math.min(boxW / im.width, boxH / im.height);
                            var dw = im.width * k, dh = im.height * k;
                            var dx = (TW - dw) / 2, dy = 44;
                            g.drawImage(im, dx, dy, dw, dh);
                            if (ocv) g.drawImage(ocv, dx, dy, dw, dh);   // 手绘层同矩形叠上去
                        }
                        g.textAlign = 'center';
                        g.fillStyle = INK;
                        g.font = 'bold 26px ' + FONT;
                        if (meta.title) g.fillText(String(meta.title).slice(0, 40), TW / 2, 34);
                        g.font = '21px ' + FONT;
                        g.fillStyle = SUB;
                        g.textAlign = 'left';
                        var y0 = TH - capH - 34;
                        capLines.forEach(function (ln, i) { g.fillText(ln, 70, y0 + i * 30); });
                        g.fillStyle = 'rgba(243,239,226,.35)';
                        g.font = '13px ' + FONT;
                        g.textAlign = 'right';
                        g.fillText(String(meta.stamp || ''), TW - 34, TH - 16);
                        resolve(out.toDataURL('image/png'));
                    }
                    if (!url) { compose(null); return; }
                    var im = new Image();
                    im.onload = function () { compose(im); };
                    im.onerror = function () { compose(null); };
                    im.src = url;
                    setTimeout(function () { compose(null); }, 4000);   // 兼偶发解码挂死
                });
            },
            dispose: function () {
                disposed = true;
                if (ovRaf) { cancelAnimationFrame(ovRaf); ovRaf = null; }
                try { chart.dispose(); } catch (e) { /* ignore */ }
                if (wrap.parentNode) wrap.parentNode.removeChild(wrap);
                ov = null; sub = null;
            }
        };
        return inst;
    }

    function wrapText(g, text, maxW, size) {
        text = String(text || '').replace(/[\r\n\t]+/g, ' ');
        if (!text) return [];
        g.font = size + 'px ' + FONT;
        var lines = [], cur = '';
        for (var i = 0; i < text.length; i++) {
            var ch = text.charAt(i);
            if (g.measureText(cur + ch).width > maxW && cur) { lines.push(cur); cur = ch; }
            else cur += ch;
            if (lines.length >= 6) break;
        }
        if (cur && lines.length < 7) lines.push(cur);
        if (lines.length > 6) { lines = lines.slice(0, 6); lines[5] = lines[5].slice(0, -1) + '\u2026'; }
        return lines;
    }

    global.TBCharts = {
        ready: function () { return { echarts: !!global.echarts, rough: !!global.rough }; },
        colors: COLORS, ink: INK, bg: BG, font: FONT,
        create: create
    };
})(window);
