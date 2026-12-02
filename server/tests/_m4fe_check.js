// M4 前端自证：提取 learn_goals.html 全部内联 script 做语法检查（node --check 等价）
const fs = require('fs');
const html = fs.readFileSync(String.raw`e:\LLM\LectureLearnLoop\server\templates\pages\learn_goals.html`, 'utf8');
const re = /<script(?![^>]*src=)[^>]*>([\s\S]*?)<\/script>/gi;
let m, i = 0, bad = 0;
while ((m = re.exec(html))) {
    i++;
    try { new Function(m[1]); } catch (e) {
        bad++;
        console.log('SCRIPT#' + i + ' SYNTAX ERROR: ' + e.message);
        const lines = m[1].split('\n');
        console.log('  len=' + lines.length + ' lines');
    }
}
// 渲染断言：新增关键片段必须在文件里
const musts = ['cg-gap-fill', 'complete-coverage', 'credits_token_ratio', 'coverage_gap', 'cgSelChars', '本次生成预计消耗约'];
musts.forEach(s => { if (html.indexOf(s) < 0) { bad++; console.log('MISSING: ' + s); } });
console.log(`checked ${i} inline scripts, problems=${bad}`);
process.exit(bad ? 1 : 0);
