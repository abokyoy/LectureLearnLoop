// 提取 practice_materials.html 内联 <script>（无 src）逐块做语法检查
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync('e:/LLM/LectureLearnLoop/server/templates/pages/practice_materials.html', 'utf8');
const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
let m, i = 0, errs = 0;
while ((m = re.exec(html)) !== null) {
    i++;
    try { new vm.Script(m[1], { filename: `block${i}` }); }
    catch (e) { errs++; console.log(`block ${i}: SYNTAX ERROR -> ${e.message}`); }
}
console.log(`blocks=${i} errors=${errs}`);
process.exit(errs ? 1 : 0);
