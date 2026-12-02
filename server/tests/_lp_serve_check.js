// 确认 6001 返回的 practice_materials 页面已含新代码标记
const http = require('http');
http.get('http://127.0.0.1:6001/practice', r => {
    let b = ''; r.on('data', d => b += d); r.on('end', () => {
        const fs = require('fs');
        const marks = ['drawLpCard', 'lpEdgePath', '_lpContentSize', "kind === 'main'", 'forceSimulation'];
        const out = marks.map(k => k + '=' + (b.includes(k) ? 'YES' : 'no')).join('\n');
        fs.writeFileSync(__dirname + '/_lp_serve_check.txt', 'status=' + r.statusCode + ' len=' + b.length + '\n' + out + '\n', 'utf8');
        console.log('status=' + r.statusCode + ' len=' + b.length + '\n' + out);
    });
}).on('error', e => { console.log('ERR ' + e.message); process.exit(1); });
