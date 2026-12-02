// P1 评审修复：spa_layout.html 内联 script 语法编译检查（Jinja 占位替换为字符串字面量）
const fs = require('fs'), vm = require('vm');
const s = fs.readFileSync('e:/LLM/LectureLearnLoop/server/templates/spa_layout.html', 'utf8');
const blocks = [...s.matchAll(/<script>([\s\S]*?)<\/script>/g)];
let fail = 0;
blocks.forEach((x, i) => {
    const src = x[1].replace(/\{\{[\s\S]*?\}\}/g, '"x"').replace(/\{%[\s\S]*?%\}/g, '');
    try { new vm.Script(src); } catch (e) { fail++; console.log('FAIL block', i, e.message); }
});
console.log('blocks=' + blocks.length + ' failed=' + fail);
process.exit(fail ? 1 : 0);
