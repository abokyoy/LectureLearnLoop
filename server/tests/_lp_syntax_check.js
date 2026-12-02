// 提取 practice_materials.html 内联 <script> 内容，逐块做语法编译检查（不执行）
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const file = path.join(__dirname, '..', 'templates', 'pages', 'practice_materials.html');
const html = fs.readFileSync(file, 'utf8');

// 匹配非 src 的 script 块
const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
let m, idx = 0, bad = 0;
const results = [];
while ((m = re.exec(html)) !== null) {
    idx++;
    const code = m[1];
    if (!code.trim()) continue;
    // 找该块起始行号
    const startLine = html.slice(0, m.index).split(/\r\n|\n/).length;
    try {
        new vm.Script(code, { filename: `block${idx}@line${startLine}` });
        results.push(`OK   block#${idx} startLine=${startLine} len=${code.length}`);
    } catch (e) {
        bad++;
        results.push(`FAIL block#${idx} startLine=${startLine}: ${e.message}`);
    }
}
fs.writeFileSync(path.join(__dirname, '_lp_syntax_result.txt'), results.join('\n') + `\n\nsummary: ${idx} blocks, ${bad} failed\n`, 'utf8');
console.log('done, failed=' + bad);
